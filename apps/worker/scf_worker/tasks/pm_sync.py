"""PM webhook board-write task (F18): ``forge.pm.process_webhook``.

Completes the inbound half of the F18 sync loop that ``pm_service`` parked
before the F01 Postgres board substrate existed. The API side verifies,
dedupes, persists, and audits a webhook delivery, then enqueues this task with
the delivery row id; here the worker:

1. loads the persisted :class:`~scf_db.models.pm.PMWebhookDelivery` + its
   :class:`~scf_db.models.pm.PMConnection` (the row carries the tenant);
2. re-fetches the authoritative issue state through the provider adapter built
   by the registry seam (``scf_integrations.pm.registry.build_adapter`` via
   ``PMConnectionService`` — the payload is only ever a hint);
3. runs :meth:`~scf_integrations.pm.sync_engine.PMSyncEngine.sync_in`, which
   maps + upserts the board task through :class:`SqlBoardWriter` (the F01
   ``SqlAlchemyBoardService`` scoped to the connection's workspace) and links
   it durably via :class:`~scf_api.services.pm_link_repository_db.DbLinkRepository`.

Idempotency is layered: the intake already dedupes on ``delivery_id`` (a
provider redelivery never enqueues twice); a Celery redelivery of the same row
early-returns once the row is marked processed; and a *distinct* delivery with
identical content is echo-suppressed by the engine's content hash (no board
write, row marked ``echo_suppressed``).

Multi-tenancy: every write surface (board service, link repository, adapter
resolution) is bound to the connection's ``workspace_id`` — a delivery can
never write outside its own tenant.

Recovery (#380): each run claims its row with a compare-and-set on status, so
a delivery is never processed twice; ``forge.pm.reprocess_stuck_deliveries``
re-enqueues rows left ``received`` (the enqueue failed); and
``forge.pm.poll_connections`` syncs items changed since each board's cursor,
recording trigger labels nothing answered as missed triggers. Polling never
starts a run.

Still parked (unchanged scope): OAuth code exchange, historical backfill,
manual conflict resolution, external delete propagation, and the outbound
``activity_events`` scan.

The pure function (``process_webhook``) is testable without Celery; the
``*_task`` body is the production seam (mirrors ``sprint_tasks.py``).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx
from sqlalchemy import and_, or_, select, update

from scf_api.observability.audit import AuditCategory, AuditLog
from scf_api.services.pm_link_repository_db import DbLinkRepository
from scf_api.services.pm_service import PMConnectionService
from scf_board import EntityNotFoundError, SqlAlchemyBoardService
from scf_contracts import AgentObjective, TaskDTO
from scf_contracts.enums import Priority, TaskStatus
from scf_contracts.env import getenv
from scf_contracts.pm import (
    ConflictPolicy,
    ScfPriority,
    ScfTask,
    StatusCategory,
    SyncDirection,
)
from scf_db.models import AgentRun
from scf_db.models.enums import PMConnectionStatus, PMDeliveryStatus, PMSyncDirection
from scf_db.models.pm import PMConnection, PMWebhookDelivery
from scf_db.models.runs import WorkflowRun as DbWorkflowRun
from scf_integrations.pm.errors import ProviderError, RateLimitError
from scf_integrations.pm.sync_engine import PMSyncEngine, ScfTaskPatch
from scf_worker.celery_app import celery_app
from scf_worker.reliability import ScfTask as ScfReliableTask
from scf_worker.reliability import TransientError

# Importing pm_dispatch registers ``forge.pm.dispatch_issue`` (this module is
# in the Celery ``include`` list; pm_dispatch rides the import).
from scf_worker.tasks.pm_dispatch import (
    DispatchOutcome,
    _hard_time_limit_s,
    _parse_dispatch_config,
    maybe_dispatch,
    maybe_queue_triage,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from scf_contracts.pm import ExternalTask, PMAdapter, SyncOutcome

logger = logging.getLogger(__name__)

#: Enqueued by name from ``scf_api.services.pm_service`` (the API cannot
#: import ``scf_worker``; the dependency runs the other way).
PM_SYNC_TASK = "forge.pm.process_webhook"
#: Periodic (beat): re-enqueue deliveries left ``received`` (#380).
PM_REPROCESS_TASK = "forge.pm.reprocess_stuck_deliveries"
#: Periodic (beat): poll boards for items changed since their cursor (#380).
PM_POLL_TASK = "forge.pm.poll_connections"

# StatusCategory <-> board TaskStatus: the sync grain is the *category*; the
# reverse map collapses the richer board states onto their category.
_CATEGORY_TO_STATUS: dict[StatusCategory, TaskStatus] = {
    StatusCategory.backlog: TaskStatus.BACKLOG,
    StatusCategory.unstarted: TaskStatus.READY,
    StatusCategory.started: TaskStatus.IN_PROGRESS,
    StatusCategory.completed: TaskStatus.DONE,
    StatusCategory.canceled: TaskStatus.CANCELLED,
}
_STATUS_TO_CATEGORY: dict[TaskStatus, StatusCategory] = {
    TaskStatus.BACKLOG: StatusCategory.backlog,
    TaskStatus.READY: StatusCategory.unstarted,
    TaskStatus.READY_FOR_AGENT: StatusCategory.unstarted,
    TaskStatus.IN_PROGRESS: StatusCategory.started,
    TaskStatus.IN_REVIEW: StatusCategory.started,
    TaskStatus.BLOCKED: StatusCategory.started,
    TaskStatus.DONE: StatusCategory.completed,
    TaskStatus.CANCELLED: StatusCategory.canceled,
}
# ScfPriority (PM grain, has ``none``) <-> board Priority (no ``none``).
_PRIORITY_TO_BOARD: dict[ScfPriority, Priority] = {
    ScfPriority.none: Priority.LOW,
    ScfPriority.low: Priority.LOW,
    ScfPriority.medium: Priority.MEDIUM,
    ScfPriority.high: Priority.HIGH,
    ScfPriority.urgent: Priority.URGENT,
}
_BOARD_TO_PRIORITY: dict[Priority, ScfPriority] = {
    Priority.LOW: ScfPriority.low,
    Priority.MEDIUM: ScfPriority.medium,
    Priority.HIGH: ScfPriority.high,
    Priority.URGENT: ScfPriority.urgent,
}


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime:
    """Normalise a (possibly naive, e.g. SQLite-read) timestamp to aware UTC."""
    if value is None:
        return _now()
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _dto_to_scf_task(dto: TaskDTO) -> ScfTask:
    """Project a board ``TaskDTO`` onto the PM-sync ``ScfTask`` grain."""
    if dto.id is None or dto.project_id is None:  # pragma: no cover - persisted DTOs carry both
        raise ValueError("persisted TaskDTO must carry id + project_id")
    return ScfTask(
        id=dto.id,
        key=dto.key or "",
        project_id=dto.project_id,
        title=dto.title,
        description_md=dto.description,
        status_category=_STATUS_TO_CATEGORY[dto.status],
        priority=_BOARD_TO_PRIORITY[dto.priority],
        assignee_email=None,  # board tasks key assignees by id, not email
        label_names=list(dto.labels),
        version=0,  # the board substrate carries no version column (see SqlBoardWriter)
        updated_at=_aware(dto.updated_at),
    )


class SqlBoardWriter:
    """The engine's ``BoardWriter`` over the F01 ``SqlAlchemyBoardService``.

    Bound to a single workspace, so every create/update lands in the
    connection's tenant only. ``expected_version`` is accepted but not enforced:
    the board substrate has no per-row version column yet; last-write-wins
    within the engine's own conflict detection (which compares content hashes,
    not versions, before ever calling ``update``).

    A patch's ``assignee_email`` is intentionally **not** written: the board keys
    assignees by ``assignee_id`` (an SCF user), not by an external email, so the
    inbound assignee is dropped at this seam rather than guessed at (resolving an
    external email to an SCF user is parked; see ``_dto_to_scf_task``).
    """

    def __init__(self, session_factory: sessionmaker[Session], workspace_id: uuid.UUID) -> None:
        self._board = SqlAlchemyBoardService(session_factory, workspace_id)

    def get(self, forge_task_id: uuid.UUID) -> ScfTask | None:
        try:
            dto = self._board.get_task(forge_task_id)
        except EntityNotFoundError:
            return None
        return _dto_to_scf_task(dto)

    def create(self, patch: ScfTaskPatch, *, source: dict) -> ScfTask:
        dto = TaskDTO(
            project_id=patch.project_id,
            title=patch.title,
            description=patch.description_md,
            status=_CATEGORY_TO_STATUS[patch.status_category],
            priority=_PRIORITY_TO_BOARD[patch.priority],
            labels=list(patch.label_names),
        )
        return _dto_to_scf_task(self._board.create_task(dto))

    def update(
        self,
        forge_task_id: uuid.UUID,
        patch: ScfTaskPatch,
        *,
        expected_version: int | None,
        source: dict,
    ) -> ScfTask:
        current = self._board.get_task(forge_task_id)
        updated = current.model_copy(
            update={
                "title": patch.title,
                "description": patch.description_md,
                "status": _CATEGORY_TO_STATUS[patch.status_category],
                "priority": _PRIORITY_TO_BOARD[patch.priority],
                "labels": list(patch.label_names),
            }
        )
        return _dto_to_scf_task(self._board.update_task(forge_task_id, updated))


class _EngineAuditSink:
    """Adapt the engine's dict-record ``AuditSink`` onto the structured AuditLog."""

    def __init__(self, audit: AuditLog, workspace_id: uuid.UUID) -> None:
        self._audit = audit
        self._workspace_id = workspace_id

    def record(self, entry: dict) -> None:
        self._audit.record(
            category=AuditCategory.SYSTEM,
            action=f"pm_sync_{entry.get('operation', 'op')}",
            workspace_id=self._workspace_id,
            connection_id=entry.get("connection_id"),
            target=entry.get("external_id"),
            status=str(entry.get("result", "ok")),
            payload_hash=entry.get("payload_hash"),
            metadata={
                "provider": entry.get("provider"),
                "direction": entry.get("direction"),
                "forge_task_id": entry.get("forge_task_id"),
            },
        )


def _mark(
    session_factory: sessionmaker[Session],
    row_id: uuid.UUID,
    status: PMDeliveryStatus,
    *,
    error: str | None = None,
) -> None:
    with session_factory() as session:
        row = session.get(PMWebhookDelivery, row_id)
        if row is None:  # pragma: no cover - row deleted mid-flight
            return
        row.status = status
        row.processed_at = _now()
        row.error = error
        session.commit()


def _claim_ttl_s() -> int:
    """How long a claim holds: past it, the claiming worker is presumed dead."""
    return _hard_time_limit_s() + 600


def _claim(
    session_factory: sessionmaker[Session], row_id: uuid.UUID, *, now: datetime | None = None
) -> bool:
    """Claim one delivery for processing with a compare-and-set on its status.

    One ``UPDATE ... WHERE`` is atomic: under Postgres a second worker's update
    waits on the row lock, re-reads the claimed row and matches nothing. A
    ``received`` or ``error`` row (a Celery retry) can be claimed, and so can a
    ``processing`` row whose claim is older than :func:`_claim_ttl_s`.
    """
    now = now or _now()
    stale = now - timedelta(seconds=_claim_ttl_s())
    with session_factory() as session:
        result = session.execute(
            update(PMWebhookDelivery)
            .where(
                PMWebhookDelivery.id == row_id,
                or_(
                    PMWebhookDelivery.status.in_(
                        (PMDeliveryStatus.RECEIVED, PMDeliveryStatus.ERROR)
                    ),
                    and_(
                        PMWebhookDelivery.status == PMDeliveryStatus.PROCESSING,
                        or_(
                            PMWebhookDelivery.claimed_at.is_(None),
                            PMWebhookDelivery.claimed_at < stale,
                        ),
                    ),
                ),
            )
            .values(status=PMDeliveryStatus.PROCESSING, claimed_at=now)
        )
        session.commit()
        return getattr(result, "rowcount", 0) == 1


def _result(action: str, row_id: uuid.UUID, **extra: str | None) -> dict[str, str | None]:
    return {"action": action, "delivery_row_id": str(row_id), **extra}


def _is_transient(exc: BaseException) -> bool:
    """Is ``exc`` a *retryable* provider failure (vs. a deterministic one)?

    Transient (retry with backoff): a provider rate-limit (429 — always resolves)
    or an upstream **5xx** ``ProviderError`` blip, plus raw network faults
    (connect / timeout — ``httpx.TransportError`` and its subclasses, which is
    what the real provider adapters' transport actually raises, e.g.
    ``httpx.ConnectError`` / ``httpx.ReadTimeout``). Everything else is
    deterministic and must fail fast to ``ERROR`` — auth, not-found, unmappable
    field, sync-conflict, an *unsupported* provider (a ``ProviderError`` with no
    5xx status, e.g. the registry's ``unsupported PM provider``), or a malformed
    payload — because retrying it only burns the budget and delays the terminal
    state.
    """
    if isinstance(exc, RateLimitError):
        return True
    if isinstance(exc, ProviderError):
        return exc.status_code is not None and exc.status_code >= 500
    return isinstance(exc, ConnectionError | TimeoutError | httpx.TransportError)


async def _fetch_and_sync(
    adapter: PMAdapter, engine: PMSyncEngine, external_id: str
) -> SyncOutcome:
    external: ExternalTask = await adapter.fetch_external(external_id)
    return await engine.sync_in(external)


def _dispatch_error(outcome: DispatchOutcome | None) -> str | None:
    """The delivery-row note for a refused dispatch (spec M M3: record why)."""
    if outcome is not None and outcome.action == "skipped":
        return f"dispatch_skipped: {outcome.reason}"
    return None


def process_webhook(
    session_factory: sessionmaker[Session],
    delivery_row_id: uuid.UUID,
    *,
    connections: PMConnectionService,
    audit: AuditLog | None = None,
    payload: dict | None = None,
    enqueue_run: Callable[[AgentObjective], None] | None = None,
) -> dict[str, str | None]:
    """Re-fetch the changed issue for one persisted delivery and upsert the board.

    Idempotent: an already-processed row early-returns; identical redelivered
    content is echo-suppressed by the engine's content hash.

    Failure semantics (honest): any fetch / board-write failure first marks the
    row ``error`` (truncated). A *transient* provider failure — a rate-limit, an
    upstream 5xx, a raw network blip — is then re-raised as
    :class:`~scf_worker.reliability.TransientError`, so the
    :class:`~scf_worker.reliability.ScfTask` base auto-retries it ``N`` times
    with exponential backoff; only once that budget is spent does the row stay
    ``ERROR``. A *permanent* failure — auth, not-found, unmappable field, an
    unsupported provider, a malformed payload — is re-raised as-is and lands
    ``ERROR`` immediately (retrying it only burns the budget). Either way the
    independent recovery path is the next webhook for the same issue, which
    re-fetches authoritative state and re-runs from ``received``.
    """
    audit = audit or AuditLog()
    with session_factory() as session:
        row = session.get(PMWebhookDelivery, delivery_row_id)
        if row is None:
            logger.warning("pm_sync: delivery row %s not found; dropping", delivery_row_id)
            return _result("missing_delivery", delivery_row_id)
        session.expunge(row)

    if row.status in (PMDeliveryStatus.PROCESSED, PMDeliveryStatus.ECHO_SUPPRESSED):
        return _result("already_processed", delivery_row_id)
    if row.status == PMDeliveryStatus.SKIPPED:
        return _result("skipped", delivery_row_id)
    if not _claim(session_factory, delivery_row_id):
        # Another worker holds this row (a re-enqueued or redelivered task).
        return _result("already_claimed", delivery_row_id)
    if row.hint is not None:
        # The row is the durable hint; the task argument only serves messages
        # queued before the hint was stored on the row (#380).
        payload = row.hint

    if row.event_type == "issue.deleted":
        # External delete propagation follows the connection's
        # ``on_external_delete`` policy — parked; never a blind board delete.
        _mark(session_factory, delivery_row_id, PMDeliveryStatus.SKIPPED)
        return _result("skipped_delete", delivery_row_id)

    if payload and payload.get("forge_run_marker"):
        # Spec M M2: the tracker echoed SCF's own run-state comment. Intake
        # normally suppresses this before enqueue; this guards a re-drive.
        _mark(session_factory, delivery_row_id, PMDeliveryStatus.ECHO_SUPPRESSED)
        return _result("skipped_echo", delivery_row_id)

    if row.connection_id is None:
        _mark(session_factory, delivery_row_id, PMDeliveryStatus.SKIPPED)
        return _result("skipped", delivery_row_id)

    connection = connections.get_connection_any_workspace(row.connection_id)
    if connection is None:
        _mark(session_factory, delivery_row_id, PMDeliveryStatus.SKIPPED)
        return _result("skipped", delivery_row_id)
    if (
        connection.status == PMConnectionStatus.DISABLED
        or connection.sync_direction == PMSyncDirection.OUTBOUND_ONLY
    ):
        _mark(session_factory, delivery_row_id, PMDeliveryStatus.SKIPPED)
        return _result("skipped", delivery_row_id)

    dispatch: DispatchOutcome | None = None
    try:
        # Board sync first, so a dispatch-created run can link to the board
        # task; a delivery with no actionable external id (a pull request,
        # another repository) skips sync but still gets its dispatch refusal
        # recorded below.
        outcome = (
            None
            if row.external_id is None
            else _sync_delivery(session_factory, connections, connection, row, audit)
        )
        if payload is not None:
            dispatch = maybe_dispatch(
                session_factory,
                connection=connection,
                delivery=row,
                payload=payload,
                connections=connections,
                enqueue_run=enqueue_run,
                audit=audit,
            )
            _queue_triage(session_factory, connection, row, payload)
    except Exception as exc:
        _mark(session_factory, delivery_row_id, PMDeliveryStatus.ERROR, error=str(exc)[:2000])
        logger.exception(
            "pm_sync: board write failed for delivery %s (connection %s)",
            delivery_row_id,
            row.connection_id,
        )
        # Transient provider blips retry with backoff on the ScfTask base;
        # deterministic failures fail fast to ERROR (see module docstring).
        if _is_transient(exc):
            raise TransientError(str(exc)) from exc
        raise

    if outcome is None:
        _mark(
            session_factory,
            delivery_row_id,
            PMDeliveryStatus.SKIPPED,
            error=_dispatch_error(dispatch),
        )
        return _result(
            "skipped",
            delivery_row_id,
            dispatch_action=dispatch.action if dispatch else None,
            dispatch_reason=dispatch.reason if dispatch else None,
        )

    status = (
        PMDeliveryStatus.ECHO_SUPPRESSED
        if outcome.action == "skipped_echo"
        else PMDeliveryStatus.PROCESSED
    )
    _mark(session_factory, delivery_row_id, status, error=_dispatch_error(dispatch))
    return _result(
        outcome.action,
        delivery_row_id,
        forge_task_id=str(outcome.forge_task_id) if outcome.forge_task_id else None,
        external_id=outcome.external_id,
        dispatch_action=dispatch.action if dispatch else None,
        dispatch_reason=dispatch.reason if dispatch else None,
        run_id=dispatch.run_id if dispatch else None,
    )


def _queue_triage(
    session_factory: sessionmaker[Session],
    connection: PMConnection,
    row: PMWebhookDelivery,
    payload: dict,
) -> None:
    """Queue triage for an opened issue (#398); a failure never fails the delivery."""
    try:
        maybe_queue_triage(session_factory, connection=connection, delivery=row, payload=payload)
    except Exception:
        logger.exception("pm_sync: triage was not queued for delivery %s", row.delivery_id)


def _sync_delivery(
    session_factory: sessionmaker[Session],
    connections: PMConnectionService,
    connection: PMConnection,
    row: PMWebhookDelivery,
    audit: AuditLog,
) -> SyncOutcome:
    adapter, engine = _sync_engine(session_factory, connections, connection, audit)
    assert row.external_id is not None  # guarded by the caller
    return asyncio.run(_fetch_and_sync(adapter, engine, row.external_id))


def sync_external_task(
    session_factory: sessionmaker[Session],
    connections: PMConnectionService,
    connection: PMConnection,
    external: ExternalTask,
    audit: AuditLog | None = None,
) -> uuid.UUID | None:
    """Upsert an already-fetched tracker item onto the board; return its task id.

    Issue dispatch uses it when the item has no linked board task yet, so a
    governed run always has the task a workflow run needs (#171).
    """
    _, engine = _sync_engine(session_factory, connections, connection, audit or AuditLog())
    return asyncio.run(engine.sync_in(external)).forge_task_id


def _sync_engine(
    session_factory: sessionmaker[Session],
    connections: PMConnectionService,
    connection: PMConnection,
    audit: AuditLog,
) -> tuple[PMAdapter, PMSyncEngine]:
    # Resolved through the registry seam (``build_adapter``) and scoped to the
    # connection's workspace + project — never a cross-tenant adapter.
    adapter = connections.adapter_for(connection)
    engine = PMSyncEngine(
        adapter=adapter,
        links=DbLinkRepository(session_factory),
        board=SqlBoardWriter(session_factory, connection.workspace_id),
        audit=_EngineAuditSink(audit, connection.workspace_id),
        connection_id=connection.id,
        workspace_id=connection.workspace_id,
        scf_project_id=connection.project_id,
        conflict_policy=ConflictPolicy(connection.conflict_policy.value),
        sync_direction=SyncDirection(connection.sync_direction.value),
    )
    return adapter, engine


# --------------------------------------------------------------------------- #
# Reprocessing stuck deliveries (#380)                                        #
# --------------------------------------------------------------------------- #


def reprocess_stuck_deliveries(
    session_factory: sessionmaker[Session],
    *,
    enqueue: Callable[[uuid.UUID], None],
    older_than_s: float,
    limit: int,
    now: datetime | None = None,
) -> list[uuid.UUID]:
    """Re-enqueue deliveries left ``received`` longer than ``older_than_s``.

    Oldest first, at most ``limit`` per run. A ``processing`` row whose claim
    went stale (its worker died) is re-enqueued too. Re-enqueueing a row that
    is merely slow is safe: :func:`_claim` lets one worker process it.
    """
    now = now or _now()
    received_before = now - timedelta(seconds=older_than_s)
    stale = now - timedelta(seconds=_claim_ttl_s())
    with session_factory() as session:
        row_ids = session.scalars(
            select(PMWebhookDelivery.id)
            .where(
                or_(
                    and_(
                        PMWebhookDelivery.status == PMDeliveryStatus.RECEIVED,
                        PMWebhookDelivery.received_at < received_before,
                    ),
                    and_(
                        PMWebhookDelivery.status == PMDeliveryStatus.PROCESSING,
                        PMWebhookDelivery.claimed_at < stale,
                    ),
                )
            )
            .order_by(PMWebhookDelivery.received_at)
            .limit(limit)
        ).all()
    enqueued: list[uuid.UUID] = []
    for row_id in row_ids:
        try:
            enqueue(row_id)
        except Exception:
            # The broker is down: the rows stay put for the next sweep.
            logger.warning("pm reprocess: enqueue failed for delivery %s", row_id, exc_info=True)
            break
        enqueued.append(row_id)
    return enqueued


# --------------------------------------------------------------------------- #
# Polling boards (#380)                                                       #
# --------------------------------------------------------------------------- #

#: How many missed triggers a connection keeps (newest kept).
_MISSED_TRIGGER_CAP = 100


async def _walk_changed(
    adapter: PMAdapter, engine: PMSyncEngine, since: datetime, page_size: int
) -> tuple[datetime, list[ExternalTask]]:
    """Sync every item changed since ``since``; return the newest change and the items."""
    newest = since
    seen: list[ExternalTask] = []
    cursor: str | None = None
    while True:
        items, cursor = await adapter.list_external(
            cursor=cursor, limit=page_size, updated_since=since
        )
        for item in items:
            await engine.sync_in(item)
            newest = max(newest, _aware(item.external_updated_at))
        seen.extend(items)
        if not cursor:
            return newest, seen


def _missed_triggers(
    session_factory: sessionmaker[Session],
    connection: PMConnection,
    items: list[ExternalTask],
    now: datetime,
) -> list[dict[str, str]]:
    """Items carrying the trigger label that no delivery and no run answered.

    A delivery answers when its stored hint names the trigger label; a run
    answers when its tracker context names the item. These are shown to a
    person and never acted on: polling never starts a run.
    """
    config = _parse_dispatch_config(connection)
    if config is None or not config.enabled:
        return []
    known = {m.get("external_id") for m in connection.missed_triggers or []}
    labelled = {
        i.external_id: i for i in items if config.label_in(i.labels) and i.external_id not in known
    }
    if not labelled:
        return []
    ids = list(labelled)
    run_conn = AgentRun.inputs[("context", "tracker", "connection_id")].as_string()
    run_ext = AgentRun.inputs[("context", "tracker", "external_id")].as_string()
    wf_conn = DbWorkflowRun.context[("trigger", "tracker", "connection_id")].as_string()
    wf_ext = DbWorkflowRun.context[("trigger", "tracker", "external_id")].as_string()
    with session_factory() as session:
        answered = set(
            session.scalars(
                select(PMWebhookDelivery.external_id).where(
                    PMWebhookDelivery.connection_id == connection.id,
                    PMWebhookDelivery.external_id.in_(ids),
                    PMWebhookDelivery.hint["label"].as_string().in_(config.labels),
                )
            )
        )
        answered |= set(
            session.scalars(
                select(run_ext).where(
                    AgentRun.workspace_id == connection.workspace_id,
                    run_conn == str(connection.id),
                    run_ext.in_(ids),
                )
            )
        )
        answered |= set(
            session.scalars(
                select(wf_ext).where(
                    DbWorkflowRun.workspace_id == connection.workspace_id,
                    wf_conn == str(connection.id),
                    wf_ext.in_(ids),
                )
            )
        )
    return [
        {
            "external_id": item.external_id,
            "external_key": item.external_key,
            "url": item.url,
            "label": config.label,
            "found_at": now.isoformat(),
        }
        for external_id, item in labelled.items()
        if external_id not in answered
    ]


def _save_poll_state(
    session_factory: sessionmaker[Session], connection_id: uuid.UUID, **values: object
) -> None:
    with session_factory() as session:
        row = session.get(PMConnection, connection_id)
        if row is None:  # pragma: no cover - deleted mid-poll
            return
        for key, value in values.items():
            setattr(row, key, value)
        session.commit()


def poll_connection(
    session_factory: sessionmaker[Session],
    connection: PMConnection,
    *,
    connections: PMConnectionService,
    audit: AuditLog,
    now: datetime,
    page_size: int = 50,
    default_backoff_s: float = 60.0,
) -> str:
    """Poll one board for items changed since its cursor; return the outcome.

    The cursor advances only once every page of the walk is stored, never
    before: a walk that fails part-way keeps the old cursor and the next poll
    re-walks those items (the sync engine's content hash makes that a no-op).
    A rate limit blocks this connection until its ``Retry-After`` has passed.
    """
    blocked = connection.poll_blocked_until
    if blocked is not None and _aware(blocked) > now:
        return "rate_limited"
    adapter, engine = _sync_engine(session_factory, connections, connection, audit)
    if not getattr(adapter, "supports_changed_since", False):
        return "unsupported"
    since = _aware(connection.poll_cursor_at or connection.created_at)
    try:
        newest, items = asyncio.run(_walk_changed(adapter, engine, since, page_size))
    except RateLimitError as exc:
        wait = exc.retry_after if exc.retry_after is not None else default_backoff_s
        _save_poll_state(
            session_factory, connection.id, poll_blocked_until=now + timedelta(seconds=wait)
        )
        return "rate_limited"
    missed = _missed_triggers(session_factory, connection, items, now)
    for entry in missed:
        audit.record(
            category=AuditCategory.SYSTEM,
            action="pm_missed_trigger",
            workspace_id=connection.workspace_id,
            connection_id=str(connection.id),
            target=entry["external_id"],
            status="recorded",
        )
    _save_poll_state(
        session_factory,
        connection.id,
        last_polled_at=now,
        poll_cursor_at=newest,
        poll_blocked_until=None,
        missed_triggers=[*(connection.missed_triggers or []), *missed][-_MISSED_TRIGGER_CAP:],
    )
    return "polled"


def poll_connections(
    session_factory: sessionmaker[Session],
    *,
    connections: PMConnectionService,
    audit: AuditLog | None = None,
    now: datetime | None = None,
) -> dict[str, str]:
    """Poll every active inbound connection; one connection's failure never stops another."""
    audit = audit or AuditLog()
    now = now or _now()
    with session_factory() as session:
        rows = session.scalars(
            select(PMConnection).where(
                PMConnection.status != PMConnectionStatus.DISABLED,
                PMConnection.sync_direction != PMSyncDirection.OUTBOUND_ONLY,
            )
        ).all()
        for row in rows:
            session.expunge(row)
    outcomes: dict[str, str] = {}
    for connection in rows:
        try:
            outcomes[str(connection.id)] = poll_connection(
                session_factory, connection, connections=connections, audit=audit, now=now
            )
        except Exception:
            logger.exception("pm poll: connection %s failed", connection.id)
            outcomes[str(connection.id)] = "error"
    return outcomes


# --------------------------------------------------------------------------- #
# Production seams                                                            #
# --------------------------------------------------------------------------- #


def _session_factory() -> sessionmaker[Session]:  # pragma: no cover - prod seam
    from scf_db import create_db_engine, create_session_factory, get_database_url

    return create_session_factory(create_db_engine(get_database_url()))


def _connection_service(
    session_factory: sessionmaker[Session],
) -> PMConnectionService:  # pragma: no cover - prod seam
    from scf_api.auth.service import get_auth_service

    return PMConnectionService(
        session_factory=session_factory,
        vault=get_auth_service().vault,
        audit=AuditLog(),
    )


def process_webhook_task(
    delivery_row_id: str, payload: dict | None = None
) -> dict[str, str | None]:  # pragma: no cover
    factory = _session_factory()
    return process_webhook(
        factory,
        uuid.UUID(delivery_row_id),
        connections=_connection_service(factory),
        audit=AuditLog(),
        payload=payload,
    )


def reprocess_stuck_deliveries_task() -> int:  # pragma: no cover - prod seam
    def _enqueue(row_id: uuid.UUID) -> None:
        celery_app.send_task(PM_SYNC_TASK, args=[str(row_id)])

    return len(
        reprocess_stuck_deliveries(
            _session_factory(),
            enqueue=_enqueue,
            older_than_s=float(getenv("SCF_PM_REPROCESS_AFTER_SECONDS", "300")),
            limit=int(getenv("SCF_PM_REPROCESS_BATCH", "100")),
        )
    )


def poll_connections_task() -> dict[str, str]:  # pragma: no cover - prod seam
    factory = _session_factory()
    return poll_connections(factory, connections=_connection_service(factory))


def register_pm_sync_tasks() -> None:
    """Register the PM sync Celery task on the reliability base (idempotent).

    ``ScfTask`` gives the task ``acks_late`` + auto-retry of
    :class:`~scf_worker.reliability.TransientError` with exponential backoff
    (mirrors ``agent_runner`` / ``syncer`` / ``indexer``), so a transient
    provider blip re-fetches instead of dropping the delivery — recovery no
    longer relies solely on the next webhook event.
    """
    celery_app.task(name=PM_SYNC_TASK, base=ScfReliableTask)(process_webhook_task)
    celery_app.task(name=PM_REPROCESS_TASK)(reprocess_stuck_deliveries_task)
    celery_app.task(name=PM_POLL_TASK)(poll_connections_task)


register_pm_sync_tasks()


__all__ = [
    "PM_POLL_TASK",
    "PM_REPROCESS_TASK",
    "PM_SYNC_TASK",
    "SqlBoardWriter",
    "poll_connection",
    "poll_connections",
    "process_webhook",
    "process_webhook_task",
    "register_pm_sync_tasks",
    "reprocess_stuck_deliveries",
]
