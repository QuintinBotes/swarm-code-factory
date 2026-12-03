"""File claims and the per-repository integration slot of line runs (#183).

Every function takes the caller's session and leaves the commit to it. A claim is
decided under a transaction-scoped Postgres advisory lock keyed on the workspace and
repository, so two runs claiming at once are decided one after the other; SQLite
has no such lock and serialises writers itself. The slot is a row taken by a
conditional update, never a session lock, so a dead worker holds it no longer than
its lease.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scf_db.models.line_claims import LineIntegrationSlot, LinePathClaim

#: Above the longest station (an agent's 4 h cap): a live run renews it at every
#: station, so only a run that stopped moving lets its claims lapse.
CLAIM_LEASE = timedelta(hours=5)
#: Above ``forge.update_branch``'s longest timeout (1 h).
SLOT_LEASE = timedelta(hours=2)


def _lock_repo(session: Session, workspace_id: uuid.UUID, repo: str) -> None:
    if session.get_bind().dialect.name == "postgresql":
        key = f"line_path_claim:{workspace_id}:{repo}"
        session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))


def claim_paths(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    repo: str,
    run_id: uuid.UUID,
    paths: Iterable[str],
    now: datetime,
) -> uuid.UUID | None:
    """Replace ``run_id``'s claim in ``repo`` with ``paths``, unless another run holds one.

    Returns the other run whose active claim shares a path, recording nothing, or
    ``None`` once the claim is recorded.
    """
    wanted = sorted(set(paths))
    _lock_repo(session, workspace_id, repo)
    if wanted:
        other = session.scalar(
            select(LinePathClaim.workflow_run_id)
            .where(
                LinePathClaim.workspace_id == workspace_id,
                LinePathClaim.repo == repo,
                LinePathClaim.workflow_run_id != run_id,
                LinePathClaim.lease_expires_at > now,
                LinePathClaim.path.in_(wanted),
            )
            .limit(1)
        )
        if other is not None:
            return other
    session.execute(
        delete(LinePathClaim).where(
            LinePathClaim.workflow_run_id == run_id, LinePathClaim.repo == repo
        )
    )
    session.add_all(
        LinePathClaim(
            workspace_id=workspace_id,
            workflow_run_id=run_id,
            repo=repo,
            path=path,
            lease_expires_at=now + CLAIM_LEASE,
        )
        for path in wanted
    )
    session.flush()
    return None


def active_claims(
    session: Session, workspace_id: uuid.UUID, repo: str | None, now: datetime
) -> list[LinePathClaim]:
    """The workspace's claims whose lease has not ended, in ``repo`` if given, by path."""
    stmt = select(LinePathClaim).where(
        LinePathClaim.workspace_id == workspace_id, LinePathClaim.lease_expires_at > now
    )
    if repo is not None:
        stmt = stmt.where(LinePathClaim.repo == repo)
    order = (LinePathClaim.repo, LinePathClaim.path, LinePathClaim.workflow_run_id)
    return list(session.scalars(stmt.order_by(*order)))


def renew_claims(session: Session, run_id: uuid.UUID, now: datetime) -> None:
    """Extend every claim ``run_id`` holds to a full lease from ``now``."""
    session.execute(
        update(LinePathClaim)
        .where(LinePathClaim.workflow_run_id == run_id)
        .values(lease_expires_at=now + CLAIM_LEASE)
    )


def release_run(session: Session, run_id: uuid.UUID) -> None:
    """Drop ``run_id``'s claims and give up any slot it holds."""
    session.execute(delete(LinePathClaim).where(LinePathClaim.workflow_run_id == run_id))
    session.execute(
        update(LineIntegrationSlot)
        .where(LineIntegrationSlot.holder_run_id == run_id)
        .values(holder_run_id=None, lease_expires_at=None)
    )


def take_slot(
    session: Session, *, workspace_id: uuid.UUID, repo: str, run_id: uuid.UUID, now: datetime
) -> bool:
    """Take ``repo``'s integration slot for ``run_id``: True when it now holds it.

    It is free when no run holds it or the holder's lease has ended; taking it again
    renews the lease. Commit at once, so other runs see it.
    """
    lease = {"holder_run_id": run_id, "lease_expires_at": now + SLOT_LEASE}
    taken = session.execute(
        update(LineIntegrationSlot)
        .where(
            LineIntegrationSlot.workspace_id == workspace_id,
            LineIntegrationSlot.repo == repo,
            or_(
                LineIntegrationSlot.holder_run_id.is_(None),
                LineIntegrationSlot.holder_run_id == run_id,
                LineIntegrationSlot.lease_expires_at <= now,
            ),
        )
        .values(**lease)
    )
    if taken.rowcount:  # type: ignore[attr-defined]
        return True
    try:
        with session.begin_nested():  # the first turn on this repository makes the row
            session.add(LineIntegrationSlot(workspace_id=workspace_id, repo=repo, **lease))
    except IntegrityError:  # another run's row is there and not free
        return False
    return True


def release_slot(
    session: Session, *, workspace_id: uuid.UUID, repo: str, run_id: uuid.UUID
) -> None:
    """Give ``repo``'s slot up if ``run_id`` holds it."""
    session.execute(
        update(LineIntegrationSlot)
        .where(
            LineIntegrationSlot.workspace_id == workspace_id,
            LineIntegrationSlot.repo == repo,
            LineIntegrationSlot.holder_run_id == run_id,
        )
        .values(holder_run_id=None, lease_expires_at=None)
    )


__all__ = [
    "CLAIM_LEASE",
    "SLOT_LEASE",
    "active_claims",
    "claim_paths",
    "release_run",
    "release_slot",
    "renew_claims",
    "take_slot",
]
