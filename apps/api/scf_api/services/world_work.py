"""What the world model has waiting: for a person, and in the background (#771).

Everything is read from where it is recorded, never copied. A person's queues are the
suggestions, contradictions, doubtful facts and failed readings; the background's work is
the readings, the upkeep jobs and the syncs that feed them.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import ColumnElement, and_, case, func, or_, select
from sqlalchemy.orm import Session

from scf_api.schemas.inbox import InboxItem
from scf_api.schemas.world import QueueOut, WorldJobOut
from scf_contracts.exception_reasons import ExceptionReason
from scf_db.models import KnowledgeSource, KnowledgeSyncRun, Workspace
from scf_db.models.enums import RunStatus
from scf_db.models.world import WorldAutoAccept, WorldDocument, WorldJob, WorldProposal
from scf_world import ProposalStatus, SourceKind, WorldModelService
from scf_world.documents import (
    CANCELLED,
    LIMIT_REACHED,
    failed_readings,
    is_newest,
    pages_per_day,
)
from scf_world.jobs import upkeep_limit

#: The kinds of proposals in each queue.
SUGGESTIONS = ("fact", "withdraw")
DUPLICATES = ("merge",)
LINKS = ("link", "vocabulary")
#: A source whose last syncs failed this often in a row is reported.
FAILED_IN_A_ROW = 3

_JOB_NAMES = {
    "refresh": "Work out what follows from the facts",
    "link": "Link words to the vocabulary",
    "fact_check": "Check doubtful facts",
    "duplicates": "Look for duplicates",
    "opinion": "Get opinions on suggestions",
}
_STATES = ("running", "failed", "waiting", "cancelled")
_OPEN = (RunStatus.PENDING, RunStatus.RUNNING)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# --- for a person ----------------------------------------------------------- #


def _undecided(workspace_id: uuid.UUID) -> ColumnElement[bool]:
    return and_(
        WorldProposal.workspace_id == workspace_id,
        WorldProposal.status == ProposalStatus.PROPOSED.value,
    )


def _counted(session: Session, which: ColumnElement[bool]) -> dict[str, int]:
    """How many suggestions of each kind."""
    rows = session.execute(
        select(WorldProposal.kind, func.count()).where(which).group_by(WorldProposal.kind)
    ).tuples()
    return dict(rows.all())


def queue_counts(world: WorldModelService, workspace_id: uuid.UUID, *, now: datetime) -> QueueOut:
    waiting = _counted(world.session, _undecided(workspace_id))

    def of(kinds: Sequence[str]) -> int:
        return sum(waiting.get(kind, 0) for kind in kinds)

    return QueueOut(
        suggestions=of(SUGGESTIONS),
        duplicates=of(DUPLICATES),
        links=of(LINKS),
        contradictions=len(world.conflicts(workspace_id)),
        doubtful=world.repository.count_doubtful(workspace_id, now=now),
        failed_readings=world.session.scalar(
            select(func.count()).where(
                WorldDocument.workspace_id == workspace_id, failed_readings()
            )
        )
        or 0,
    )


def review_items(
    session: Session, workspace_id: uuid.UUID, person_id: uuid.UUID
) -> list[InboxItem]:
    """One item for all the suggestions that wait and that this person may decide."""
    theirs = and_(  # nobody decides their own, but what their agent suggested they do
        _undecided(workspace_id),
        or_(
            WorldProposal.proposer != str(person_id),
            WorldProposal.proposer_kind == SourceKind.AGENT.value,
        ),
    )
    waiting = _counted(session, theirs)
    if not waiting:
        return []
    counted = {
        tab: f"{count} {one if count == 1 else many}"
        for tab, kinds, one, many in (
            ("proposals", SUGGESTIONS, "suggestion", "suggestions"),
            ("duplicates", DUPLICATES, "duplicate", "duplicates"),
            ("links", LINKS, "word to link", "words to link"),
        )
        if (count := sum(waiting.get(kind, 0) for kind in kinds))
    }
    oldest, newest = session.execute(
        select(func.min(WorldProposal.created_at), func.max(WorldProposal.created_at)).where(theirs)
    ).one()
    *others, last = counted.values()
    return [
        InboxItem(
            # One that is hidden comes back with the next day's suggestions, not with each.
            id=f"world_review:{_utc(newest):%Y-%m-%d}",
            kind="world_review",
            exception=ExceptionReason.WORLD_REVIEW,
            title="Knowledge to review",
            reason=f"{', '.join(others)} and {last}" if others else last,
            urgency="normal",
            waiting_since=_utc(oldest),
            link=f"/world?tab={next(iter(counted))}",
        )
    ]


def alert_items(session: Session, workspace_id: uuid.UUID) -> list[InboxItem]:
    """What a daily limit stopped, a source that keeps failing to sync, and a kind of suggestion
    that SCF stopped accepting by itself (#767); each once."""
    sources = {
        source.id: source
        for source in session.scalars(
            select(KnowledgeSource).where(KnowledgeSource.workspace_id == workspace_id)
        )
    }
    items = []
    for source_id, count, tomorrow, since in session.execute(
        select(
            WorldDocument.knowledge_source_id,
            func.count(),
            func.max(WorldDocument.next_attempt_at),
            func.min(WorldDocument.updated_at),
        )
        .where(
            WorldDocument.workspace_id == workspace_id,
            WorldDocument.status == "waiting",
            WorldDocument.error == LIMIT_REACHED,
        )
        .group_by(WorldDocument.knowledge_source_id)
    ):
        source = sources.get(source_id) if source_id else None
        if source is None or not pages_per_day(source.config) or tomorrow is None:
            continue
        day = _utc(tomorrow) - timedelta(days=1)
        items.append(
            InboxItem(
                id=f"world_alert:limit:{source_id}:{day:%Y-%m-%d}",
                kind="world_alert",
                exception=ExceptionReason.WORLD_ALERT,
                title=f"{source.name} reached its daily limit",
                reason=f"{count} {'document waits' if count == 1 else 'documents wait'} to be read",
                urgency="normal",
                waiting_since=_utc(since),
                link="/knowledge/jobs",
            )
        )
    items += _stopped_upkeep(session, workspace_id)
    items += _stopped_accepting(session, workspace_id)
    for source_id, first in _failing(session, workspace_id).items():
        items.append(
            InboxItem(
                id=f"world_alert:sync:{first.id}",
                kind="world_alert",
                exception=ExceptionReason.WORLD_ALERT,
                title=f"{sources[source_id].name} keeps failing to sync",
                reason=first.error or "its last syncs failed",
                urgency="normal",
                waiting_since=_utc(first.created_at),
                link="/knowledge/jobs",
            )
        )
    return items


def _stopped_upkeep(session: Session, workspace_id: uuid.UUID) -> list[InboxItem]:
    """The upkeep jobs that wait for tomorrow because the workspace's limit is reached."""
    rows = session.scalars(
        select(WorldJob)
        .where(
            WorldJob.workspace_id == workspace_id,
            WorldJob.error == LIMIT_REACHED,
            WorldJob.next_attempt_at.is_not(None),
        )
        .order_by(WorldJob.kind)
    ).all()
    if not rows or not upkeep_limit(session.get_one(Workspace, workspace_id).settings):
        return []
    day = max(_utc(row.next_attempt_at) for row in rows if row.next_attempt_at) - timedelta(days=1)
    return [
        InboxItem(
            id=f"world_alert:upkeep:{day:%Y-%m-%d}",
            kind="world_alert",
            exception=ExceptionReason.WORLD_ALERT,
            title="The world model reached its daily limit of model calls",
            reason=f"Waiting: {', '.join(_JOB_NAMES.get(row.kind, row.kind) for row in rows)}",
            urgency="normal",
            waiting_since=min(_utc(row.updated_at) for row in rows),
            link="/knowledge/jobs",
        )
    ]


def _stopped_accepting(session: Session, workspace_id: uuid.UUID) -> list[InboxItem]:
    """Each until an admin sets the switch again, or whoever sees it hides it."""
    return [
        InboxItem(
            id=f"world_alert:auto:{row.kind}:{_utc(row.stopped_at).isoformat()}",
            kind="world_alert",
            exception=ExceptionReason.WORLD_ALERT,
            title=f"SCF stopped accepting {row.kind}s by itself",
            reason=(row.stopped_why or "").capitalize(),
            urgency="normal",
            waiting_since=_utc(row.stopped_at),
            link="/world?tab=links",
        )
        for row in session.scalars(
            select(WorldAutoAccept)
            .where(WorldAutoAccept.workspace_id == workspace_id)
            .order_by(WorldAutoAccept.kind)
        )
        if row.stopped_at is not None
    ]


def _failing(session: Session, workspace_id: uuid.UUID) -> dict[uuid.UUID, KnowledgeSyncRun]:
    """The sources whose last syncs all failed, each with the first that did."""
    run = KnowledgeSyncRun
    good = (
        select(run.knowledge_source_id, func.max(run.created_at).label("at"))
        .where(run.workspace_id == workspace_id, run.status == RunStatus.SUCCEEDED)
        .group_by(run.knowledge_source_id)
        .subquery()
    )
    since: dict[uuid.UUID, list[KnowledgeSyncRun]] = {}
    for row in session.scalars(
        select(run)
        .outerjoin(good, good.c.knowledge_source_id == run.knowledge_source_id)
        .where(
            run.workspace_id == workspace_id,
            run.status == RunStatus.FAILED,
            or_(good.c.at.is_(None), run.created_at > good.c.at),
        )
        .order_by(run.created_at, run.id)
    ):
        since.setdefault(row.knowledge_source_id, []).append(row)
    return {source: rows[0] for source, rows in since.items() if len(rows) >= FAILED_IN_A_ROW}


# --- in the background ------------------------------------------------------- #


def list_jobs(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    syncable: Callable[[KnowledgeSource], bool],
    limit: int,
    offset: int,
) -> list[WorldJobOut]:
    """The work that runs, failed, waits or was cancelled, in that order, the oldest first.

    ``syncable`` says whether a person can start a source's sync.
    """
    # shortcut: reads every page before this one again; by cursor once thousands wait.
    rows = [
        *_upkeep(session, workspace_id),
        *_syncs(session, workspace_id, syncable),
        *_readings(session, workspace_id, limit=offset + limit),
    ]
    rows.sort(key=lambda row: (_STATES.index(row.state), row.since, str(row.id)))
    return rows[offset : offset + limit]


def _readings(session: Session, workspace_id: uuid.UUID, *, limit: int) -> list[WorldJobOut]:
    cancelled = and_(WorldDocument.status == "cancelled", WorldDocument.error == CANCELLED)
    rank = case(
        {"running": 0, "failed": 1, "pending": 2, "waiting": 2}, value=WorldDocument.status, else_=3
    )
    rows = session.scalars(
        select(WorldDocument)
        .where(
            WorldDocument.workspace_id == workspace_id,
            WorldDocument.deleted_at.is_(None),
            or_(WorldDocument.status.in_(("running", "failed", "pending", "waiting")), cancelled),
            is_newest(),
        )
        .order_by(rank, WorldDocument.created_at, WorldDocument.id)
        .limit(limit)
    )
    out = []
    for row in rows:
        ended = row.status in ("failed", "cancelled")
        readable = row.text is not None and (row.knowledge_source_id or row.handed) is not None
        out.append(
            WorldJobOut(
                kind="document",
                id=row.id,
                name=(row.title if row.added_by else None) or row.path or row.source_ref,
                state="waiting" if row.status == "pending" else row.status,  # type: ignore[arg-type]
                reason=row.error,
                cost_usd=float(row.cost_usd),
                since=_utc(row.created_at),
                next_attempt_at=row.next_attempt_at,
                can_retry=ended and readable,
                can_cancel=not ended,
            )
        )
    return out


def _upkeep(session: Session, workspace_id: uuid.UUID) -> list[WorldJobOut]:
    workspace = session.get_one(Workspace, workspace_id)
    asks = bool(upkeep_limit(workspace.settings))
    out = []
    for row in session.scalars(select(WorldJob).where(WorldJob.workspace_id == workspace_id)):
        due = row.dirty_at is not None and (
            row.ran_at is None or _utc(row.dirty_at) > _utc(row.ran_at)
        )
        state: Literal["running", "failed", "waiting"]
        if row.lease_until is not None:
            state = "running"
        elif row.error and not due:
            state = "failed"
        elif due and (asks or row.kind == "refresh"):  # the others wait for an admin's limit
            state = "waiting"
        else:
            continue
        out.append(
            WorldJobOut(
                kind="upkeep",
                id=row.id,
                name=_JOB_NAMES.get(row.kind, row.kind),
                state=state,
                reason=row.error,
                cost_usd=float(row.cost_usd),
                since=_utc((row.ran_at if state != "waiting" else row.dirty_at) or row.updated_at),
                next_attempt_at=row.next_attempt_at,
                can_retry=row.lease_until is None and row.error is not None,
                can_cancel=state != "failed",
            )
        )
    return out


def _syncs(
    session: Session, workspace_id: uuid.UUID, syncable: Callable[[KnowledgeSource], bool]
) -> list[WorldJobOut]:
    """The last sync of each source, unless it went well."""
    run = KnowledgeSyncRun
    last = (
        select(run.knowledge_source_id, func.max(run.created_at).label("at"))
        .where(run.workspace_id == workspace_id)
        .group_by(run.knowledge_source_id)
        .subquery()
    )
    return [
        WorldJobOut(
            kind="sync",
            id=row.id,
            name=source.name,
            state=(
                "failed"
                if row.status is RunStatus.FAILED
                else "running"
                if row.status is RunStatus.RUNNING
                else "waiting"
            ),
            reason=row.error,
            cost_usd=None,
            since=_utc(row.started_at or row.created_at),
            next_attempt_at=None,
            can_retry=row.status is RunStatus.FAILED and syncable(source),
            # One that runs writes as it goes, so it isn't stopped halfway.
            can_cancel=row.status is RunStatus.PENDING,
        )
        for row, source in session.execute(
            select(run, KnowledgeSource)
            .join(KnowledgeSource, KnowledgeSource.id == run.knowledge_source_id)
            .join(
                last,
                and_(
                    last.c.knowledge_source_id == run.knowledge_source_id,
                    last.c.at == run.created_at,
                ),
            )
            .where(run.workspace_id == workspace_id, run.status.in_((*_OPEN, RunStatus.FAILED)))
        )
    ]


__all__ = ["alert_items", "list_jobs", "queue_counts", "review_items"]
