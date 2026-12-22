"""Upkeep of the world model in the background: which jobs are due, and who has them (#762).

One ``world_job`` row per workspace and kind. The last statement of every transaction that
changes the ledger marks the rows (:func:`note_change`), so a burst of changes becomes one
run. Every function works in the caller's transaction and leaves the commit to it.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any

from sqlalchemy import ColumnElement, and_, event, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from scf_contracts.redaction import redact_secrets
from scf_db.models import Workspace
from scf_db.models.world import WorldJob
from scf_world.documents import LEASE, LIMIT_REACHED, RETRY_AFTER, _changed, reserve

#: The jobs a change to the ledger calls for: ``refresh`` calls no model, the others do.
JOB_KINDS = ("refresh", "link", "fact_check", "duplicates", "opinion")
#: Where ``Workspace.settings`` holds the daily limit of model calls for upkeep.
_LIMIT_KEY = "world_upkeep_calls_per_day"
_BUCKET = "upkeep"
_CHANGED = "scf_world_changed"


# --- marking --------------------------------------------------------------- #


def note_change(
    session: Session, workspace_id: uuid.UUID, kinds: Sequence[str] = JOB_KINDS
) -> None:
    """Have this transaction mark the workspace's jobs due as its last statement."""
    if _CHANGED not in session.info:
        session.info[_CHANGED] = {}
        event.listen(session, "before_commit", _mark_changed)
        event.listen(session, "after_soft_rollback", _forget_changed)
    session.info[_CHANGED].setdefault(workspace_id, set()).update(kinds)


def _mark_changed(session: Session) -> None:
    if session.in_nested_transaction():
        return
    changed = session.info[_CHANGED]
    for workspace_id in sorted(changed, key=str):
        kinds = [kind for kind in JOB_KINDS if kind in changed[workspace_id]]
        mark_due(session, workspace_id, now=datetime.now(UTC), kinds=kinds)
    changed.clear()


def _forget_changed(session: Session, previous: Any) -> None:
    if not previous.nested:
        session.info[_CHANGED].clear()


def mark_due(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    now: datetime,
    kinds: Sequence[str] = JOB_KINDS,
) -> None:
    """Mark a workspace's jobs due."""
    session.flush()
    on_postgres = session.get_bind().dialect.name == "postgresql"
    insert = postgresql.insert if on_postgres else sqlite.insert
    session.execute(
        insert(WorldJob)
        .values(
            [
                {"id": uuid.uuid4(), "workspace_id": workspace_id, "kind": kind, "dirty_at": now}
                for kind in kinds
            ]
        )
        .on_conflict_do_update(
            index_elements=["workspace_id", "kind"], set_={"dirty_at": now, "updated_at": now}
        )
    )


# --- the daily limit ------------------------------------------------------- #


def upkeep_limit(settings: Mapping[str, Any] | None) -> int:
    """How many model calls a day upkeep may make; 0, the default, means none."""
    limit = (settings or {}).get(_LIMIT_KEY)
    return limit if type(limit) is int and limit > 0 else 0


def set_upkeep_limit(workspace: Workspace, calls: int) -> None:
    workspace.settings = {**(workspace.settings or {}), _LIMIT_KEY: calls}


def reserve_call(session: Session, workspace_id: uuid.UUID, *, now: datetime) -> bool:
    """Take one model call from today's limit."""
    workspace = session.get_one(Workspace, workspace_id)
    limit = upkeep_limit(workspace.settings)
    return bool(limit) and reserve(session, workspace_id, _BUCKET, 1, limit=limit, now=now)


# --- claiming -------------------------------------------------------------- #


def _waits() -> ColumnElement[bool]:
    """Something changed since the job last ran."""
    return and_(
        WorldJob.lease_until.is_(None),
        WorldJob.dirty_at.is_not(None),
        or_(WorldJob.ran_at.is_(None), WorldJob.dirty_at > WorldJob.ran_at),
    )


def _due(now: datetime) -> ColumnElement[bool]:
    changed = and_(
        _waits(),
        or_(WorldJob.next_attempt_at.is_(None), WorldJob.next_attempt_at <= now),
    )
    return or_(changed, WorldJob.lease_until < now)


def due_jobs(
    session: Session, *, now: datetime, model_configured: bool, limit: int
) -> list[uuid.UUID]:
    """Up to ``limit`` jobs to run next; one that needs a model only where upkeep is on."""
    rows = session.execute(
        select(WorldJob.id, WorldJob.kind, Workspace.settings)
        .join(Workspace, Workspace.id == WorldJob.workspace_id)
        .where(_due(now))
        .order_by(WorldJob.dirty_at, WorldJob.id)
    )
    return [
        job_id
        for job_id, kind, settings in rows
        if kind == "refresh" or (model_configured and upkeep_limit(settings))
    ][:limit]


@dataclass(frozen=True)
class JobClaim:
    """A job one worker holds; the end of its lease tells it from any other's claim."""

    job_id: uuid.UUID
    workspace_id: uuid.UUID
    kind: str
    attempt: int
    lease_until: datetime

    def held(self) -> ColumnElement[bool]:
        return and_(WorldJob.id == self.job_id, WorldJob.lease_until == self.lease_until)


def claim_job(session: Session, job_id: uuid.UUID, *, now: datetime) -> JobClaim | None:
    """Claim a due job; ``None`` when it is not due or another worker has it.

    ``ran_at`` is the time of the claim, so a change made while it runs makes it due again.
    """
    lease = now + LEASE
    if not _changed(
        session,
        update(WorldJob)
        .where(WorldJob.id == job_id, _due(now))
        .values(ran_at=now, lease_until=lease, next_attempt_at=None),
    ):
        return None
    row = session.get_one(WorldJob, job_id, populate_existing=True)
    row.attempts = row.attempts + 1 if row.attempts <= len(RETRY_AFTER) else 1
    session.flush()
    return JobClaim(job_id, row.workspace_id, row.kind, row.attempts, lease)


def update_job(session: Session, claim: JobClaim, **values: Any) -> bool:
    """Set ``values`` on a claimed job; ``False`` once it is no longer the claimer's."""
    return _changed(session, update(WorldJob).where(claim.held()).values(**values))


def finish_job(session: Session, claim: JobClaim) -> bool:
    return update_job(session, claim, attempts=0, lease_until=None, error=None)


def pause_job(session: Session, claim: JobClaim, *, now: datetime) -> bool:
    """Leave the rest of a job until tomorrow, when the daily limit starts again."""
    return update_job(
        session,
        claim,
        attempts=0,
        ran_at=None,
        lease_until=None,
        next_attempt_at=datetime.combine(now.date() + timedelta(days=1), time(), UTC),
        error=LIMIT_REACHED,
    )


def fail_job(session: Session, claim: JobClaim, reason: str, *, now: datetime) -> None:
    """End a run that failed: tried again after a wait, or left until something changes."""
    values: dict[str, Any] = {"lease_until": None, "error": redact_secrets(reason)[:500]}
    if claim.attempt <= len(RETRY_AFTER):
        values |= {"ran_at": None, "next_attempt_at": now + RETRY_AFTER[claim.attempt - 1]}
    update_job(session, claim, **values)


def cancel_job(session: Session, job_id: uuid.UUID) -> bool:
    """Stop a job until something changes; one that runs stops at its next model call."""
    return _changed(
        session,
        update(WorldJob)
        .where(WorldJob.id == job_id, or_(WorldJob.lease_until.is_not(None), _waits()))
        .values(dirty_at=None, lease_until=None, next_attempt_at=None, attempts=0, error=None),
    )


def retry_job(session: Session, job_id: uuid.UUID, *, now: datetime) -> bool:
    """Run a job that failed again."""
    return _changed(
        session,
        update(WorldJob)
        .where(WorldJob.id == job_id, WorldJob.lease_until.is_(None), WorldJob.error.is_not(None))
        .values(dirty_at=now, ran_at=None, next_attempt_at=None, attempts=0, error=None),
    )


__all__ = [
    "JOB_KINDS",
    "JobClaim",
    "cancel_job",
    "claim_job",
    "due_jobs",
    "fail_job",
    "finish_job",
    "mark_due",
    "note_change",
    "pause_job",
    "reserve_call",
    "retry_job",
    "set_upkeep_limit",
    "update_job",
    "upkeep_limit",
]
