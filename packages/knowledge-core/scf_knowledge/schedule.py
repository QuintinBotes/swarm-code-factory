"""When a source is read again, and its one open sync run at a time (#778).

Every function works in the caller's transaction and leaves the commit to it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_db.models import KnowledgeSource, KnowledgeSyncRun
from scf_db.models.enums import RunStatus, SyncMode

__all__ = [
    "REFRESH_CHOICES",
    "OpenRunError",
    "due_sources",
    "open_run",
    "refuse_open_run",
    "schedule",
    "settle",
    "take_due",
]

#: What a person can choose: hourly, daily or weekly; or by hand, which is none.
REFRESH_CHOICES = (60, 1_440, 10_080)
#: The longest a source that keeps failing waits, unless it was to wait longer anyway.
LONGEST_WAIT = 10_080


class OpenRunError(RuntimeError):
    """A source has a sync run that is waiting or running."""

    def __init__(self, run: KnowledgeSyncRun) -> None:
        super().__init__(f"sync run {run.id} of this source is {run.status.value}")
        self.run_id = run.id


def refuse_open_run(session: Session, source_id: uuid.UUID) -> None:
    """Raise :class:`OpenRunError` when the source has a waiting or running run (#560)."""
    run = session.scalars(
        select(KnowledgeSyncRun)
        .where(
            KnowledgeSyncRun.knowledge_source_id == source_id,
            KnowledgeSyncRun.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
        )
        .limit(1)
    ).first()
    if run is not None:
        raise OpenRunError(run)


def open_run(session: Session, source_id: uuid.UUID, mode: SyncMode) -> KnowledgeSyncRun:
    """A new waiting run of the source; raises ``LookupError`` when the source is gone."""
    # The source row lock serialises those who ask at once, so one source gets one open run.
    source = session.scalar(
        select(KnowledgeSource).where(KnowledgeSource.id == source_id).with_for_update()
    )
    if source is None:
        raise LookupError(f"knowledge source {source_id} not found")
    refuse_open_run(session, source_id)
    # created_at set here, not by the database: it orders a source's runs.
    run = KnowledgeSyncRun(
        workspace_id=source.workspace_id,
        knowledge_source_id=source_id,
        mode=mode,
        status=RunStatus.PENDING,
        created_at=datetime.now(UTC),
    )
    session.add(run)
    session.flush()
    return run


def schedule(source: KnowledgeSource, *, now: datetime) -> None:
    """Set when ``source`` is next read: each failure in a row doubles the wait."""
    minutes = source.refresh_minutes
    if minutes is None:
        source.next_refresh_at = None
        return
    # 2 to the 20th is past the longest wait whatever the minutes are.
    wait = min(minutes * 2 ** min(source.failures or 0, 20), max(LONGEST_WAIT, minutes))
    source.next_refresh_at = now + timedelta(minutes=wait)


def settle(source: KnowledgeSource, *, ok: bool, now: datetime) -> None:
    """Note how a sync of ``source`` ended, whoever started it."""
    source.failures = 0 if ok else (source.failures or 0) + 1
    schedule(source, now=now)


def due_sources(session: Session, *, now: datetime, limit: int = 500) -> list[uuid.UUID]:
    """The sources that are to be read again, those that waited longest first."""
    return list(
        session.scalars(
            select(KnowledgeSource.id)
            .where(KnowledgeSource.next_refresh_at <= now)
            .order_by(KnowledgeSource.next_refresh_at)
            .limit(limit)
        )
    )


def take_due(session: Session, source_id: uuid.UUID, *, now: datetime) -> KnowledgeSource | None:
    """``source_id`` if it is still due; its next time is set first, so one caller gets it.

    A sync that never reports how it ended is tried again after that time.
    """
    source = session.scalar(
        select(KnowledgeSource)
        .where(KnowledgeSource.id == source_id, KnowledgeSource.next_refresh_at <= now)
        .with_for_update(skip_locked=True)
    )
    if source is not None:
        schedule(source, now=now)
        session.flush()
    return source
