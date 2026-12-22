"""Delete what a workspace keeps no longer (#949): run logs, and unused search content.

``scf.retention.sweep`` runs daily, and does nothing in a workspace without a
``workspace_retention`` row. Of a finished run it deletes the logs only: its events, its
recordings and its steps. The run, its result and what proves it (approvals,
attestations, risk, costs, the audit log) stay.

It works in batches within the ordinary task limit. A sweep that runs out of time queues
the next one, which goes on with the workspace it was in. The audit log never misses what
was deleted: a batch of runs commits with its entry, and search content, which goes in
many transactions, is announced first.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import CursorResult, delete, func, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts.audit import AuditEvent
from scf_db.audit.writer import SqlAuditWriter
from scf_db.base import allow_erasing
from scf_db.models import (
    AgentRun,
    AgentRunEvent,
    ApprovalRequest,
    KnowledgeSource,
    KnowledgeSyncRun,
    RunRecording,
    SubAgentRun,
    WorkflowRun,
    WorkspaceRetention,
)
from scf_db.models.enums import RunStatus
from scf_db.session import create_session_factory
from scf_knowledge import PgVectorStore, purge_index
from scf_worker.celery_app import RELIABILITY, celery_app

__all__ = ["RETENTION_TASK", "OutOfTimeError", "delete_index", "delete_run_logs", "sweep"]

logger = logging.getLogger("scf.retention")

RETENTION_TASK = "scf.retention.sweep"
APPLIED = "workspace.retention_applied"
#: Runs, or recordings, per transaction.
_PAGE = 200
#: The source of the documents people add by hand (#777): no sync would fill it again.
_ADDED_URI = "scf:added"
_OPEN = (RunStatus.PENDING, RunStatus.RUNNING)


class OutOfTimeError(Exception):
    """The sweep's time is used up; what is left is for the next one."""


def _audit(session: Session, workspace_id: uuid.UUID, action: str, details: dict[str, Any]) -> None:
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=workspace_id,
            action=action,
            target_type="workspace",
            target_id=workspace_id,
            details=details,
        )
    )


def delete_run_logs(
    factory: sessionmaker[Session],
    workspace_id: uuid.UUID,
    before: datetime,
    counts: Counter[str],
    check_time: Callable[[], None],
) -> None:
    """Delete the logs of the workspace's runs that finished before ``before``."""
    # A run whose workflow goes on, or that waits for a decision, still needs its log.
    going_on = (
        select(WorkflowRun.id)
        .where(
            WorkflowRun.id == AgentRun.workflow_run_id,
            or_(WorkflowRun.completed_at.is_(None), WorkflowRun.completed_at >= before),
        )
        .exists()
    )
    undecided = (
        select(ApprovalRequest.id)
        .where(
            ApprovalRequest.status == RunStatus.PENDING,
            or_(
                ApprovalRequest.agent_run_id == AgentRun.id,
                ApprovalRequest.workflow_run_id == AgentRun.workflow_run_id,
            ),
        )
        .exists()
    )
    has_log = or_(
        AgentRun.steps != [],
        select(AgentRunEvent.id)
        .where(AgentRunEvent.run_id == AgentRun.id, AgentRunEvent.workspace_id == workspace_id)
        .exists(),
        select(RunRecording.id)
        .where(RunRecording.agent_run_id == AgentRun.id, RunRecording.workspace_id == workspace_id)
        .exists(),
        select(SubAgentRun.id)
        .where(SubAgentRun.parent_agent_run_id == AgentRun.id, SubAgentRun.steps != [])
        .exists(),
    )
    finished = (
        select(AgentRun.id)
        .where(
            AgentRun.workspace_id == workspace_id,
            AgentRun.completed_at < before,
            AgentRun.status.not_in(_OPEN),
            ~going_on,
            ~undecided,
            has_log,
        )
        .limit(_PAGE)
    )
    # A recording can name only its workflow run.
    recordings = (
        select(RunRecording.id)
        .join(WorkflowRun, WorkflowRun.id == RunRecording.workflow_run_id)
        .where(
            RunRecording.workspace_id == workspace_id,
            RunRecording.agent_run_id.is_(None),
            WorkflowRun.completed_at < before,
        )
        .limit(_PAGE)
    )

    def execute(session: Session, statement: Any) -> int:
        result = session.execute(statement.execution_options(synchronize_session=False))
        return cast("CursorResult[Any]", result).rowcount

    while True:
        check_time()
        with factory() as session:
            runs = session.scalars(finished).all()
            loose = session.scalars(recordings).all()
            if not runs and not loose:
                return
            allow_erasing(session, workspace_id)
            events = execute(
                session,
                delete(AgentRunEvent).where(
                    AgentRunEvent.workspace_id == workspace_id, AgentRunEvent.run_id.in_(runs)
                ),
            )
            deleted = execute(
                session,
                delete(RunRecording).where(
                    RunRecording.workspace_id == workspace_id,
                    or_(RunRecording.agent_run_id.in_(runs), RunRecording.id.in_(loose)),
                ),
            )
            # The inbox and the lists go by when a run last changed.
            unchanged = {"updated_at": AgentRun.updated_at}
            execute(
                session, update(AgentRun).where(AgentRun.id.in_(runs)).values(steps=[], **unchanged)
            )
            execute(
                session,
                update(SubAgentRun)
                .where(SubAgentRun.parent_agent_run_id.in_(runs))
                .values(steps=[]),
            )
            batch = {"runs": len(runs), "events": events, "recordings": deleted}
            _audit(session, workspace_id, APPLIED, batch)
            session.commit()
        counts.update(batch)


def delete_index(
    factory: sessionmaker[Session],
    workspace_id: uuid.UUID,
    before: datetime,
    counts: Counter[str],
    check_time: Callable[[], None],
) -> None:
    """Empty the search content of the workspace's sources last synced before ``before``.

    The source stays, and its next sync reads everything again.
    """
    store = PgVectorStore(factory, None)
    unused = (
        KnowledgeSource.workspace_id == workspace_id,
        KnowledgeSource.uri != _ADDED_URI,
        KnowledgeSource.last_synced_at < before,
        KnowledgeSource.chunk_count > 0,
        ~select(KnowledgeSyncRun.id)
        .where(
            KnowledgeSyncRun.knowledge_source_id == KnowledgeSource.id,
            KnowledgeSyncRun.status.in_(_OPEN),
        )
        .exists(),
    )
    with factory() as session:
        due = session.scalars(select(KnowledgeSource.id).where(*unused)).all()
    for source_id in due:
        check_time()
        with factory() as session:
            # Before the first chunk goes, for good: a stop halfway must leave neither the
            # commit that a push's sync (#948) reads the changes since, nor no record.
            due_still = session.scalar(
                update(KnowledgeSource)
                .where(KnowledgeSource.id == source_id, *unused)
                .values(last_synced_commit=None)
                .returning(KnowledgeSource.chunk_count)
                .execution_options(synchronize_session=False)
            )
            if due_still is None:
                continue  # synced or deleted since
            details = {"source_id": str(source_id), "chunks": due_still}
            _audit(session, workspace_id, "workspace.retention_started", details)
            session.commit()
        removed = 0

        def progress(chunks: int) -> None:
            nonlocal removed
            removed = chunks
            check_time()

        try:
            with factory() as session:
                # Holds back a sync's start, which locks the source, but no request for one.
                held = session.scalar(
                    select(KnowledgeSource.id)
                    .where(KnowledgeSource.id == source_id, *unused)
                    .with_for_update(key_share=True, skip_locked=True)
                )
                if held is None:
                    continue  # synced or deleted since
                # The ledger first: a stop after the last chunk must not leave it.
                purge_index(factory, source_id)
                store.delete_chunks(str(source_id), progress=progress)
            counts.update(sources=1)
        finally:
            if removed:  # a source with chunks left is due again
                store.refresh_counts(str(source_id))
                counts.update(chunks=removed)
                with factory() as session:
                    details = {"source_id": str(source_id), "chunks": removed}
                    _audit(session, workspace_id, APPLIED, details)
                    session.commit()


def sweep(
    factory: sessionmaker[Session],
    *,
    now: datetime,
    seconds: float,
    again: Callable[[uuid.UUID], None],
    start: uuid.UUID | None = None,
) -> dict[str, dict[str, int]]:
    """Apply every workspace's retention, from ``start`` on; what was deleted, by workspace.

    After ``seconds`` it stops between two batches and calls ``again`` with the workspace
    to go on from. It does nothing while another sweep runs.
    """
    deadline = time.monotonic() + seconds

    def check_time() -> None:
        if time.monotonic() >= deadline:
            raise OutOfTimeError

    moment = now.astimezone(UTC).replace(tzinfo=None)  # as the finishing times are stored
    done: dict[str, dict[str, int]] = {}
    failed: list[str] = []
    unfinished: uuid.UUID | None = None
    with factory() as guard:
        # Held until this session closes: two sweeps would count the same runs twice.
        key = func.hashtextextended(RETENTION_TASK, 0)
        if not guard.scalar(select(func.pg_try_advisory_xact_lock(key))):
            return {}
        due = select(WorkspaceRetention).order_by(WorkspaceRetention.workspace_id)
        if start is not None:
            due = due.where(WorkspaceRetention.workspace_id >= start)
        for setting in guard.scalars(due).all():
            workspace_id = setting.workspace_id
            counts: Counter[str] = Counter()
            try:
                if setting.run_log_days is not None:
                    before = moment - timedelta(days=setting.run_log_days)
                    delete_run_logs(factory, workspace_id, before, counts, check_time)
                if setting.index_days is not None:
                    before = moment - timedelta(days=setting.index_days)
                    delete_index(factory, workspace_id, before, counts, check_time)
            except SoftTimeLimitExceeded:
                raise
            except OutOfTimeError:
                unfinished = workspace_id
            except Exception:  # must not stop the other workspaces' retention
                logger.exception("retention failed in workspace %s", workspace_id)
                failed.append(str(workspace_id))
            if counts:
                done[str(workspace_id)] = dict(counts)
            if unfinished is not None:
                break
    if unfinished is not None:  # after the lock went, or the next one would do nothing
        again(unfinished)
    if failed:
        raise RuntimeError(f"retention failed in {len(failed)} workspaces: {', '.join(failed)}")
    return done


@celery_app.task(name=RETENTION_TASK)
def sweep_task(start: str | None = None) -> dict[str, dict[str, int]]:
    """Celery entrypoint, on the beat once a day; ``start`` is the workspace to go on from."""
    return sweep(
        create_session_factory(),
        now=datetime.now(UTC),
        seconds=RELIABILITY.task_soft_time_limit * 0.8,  # the rest is for the batch it is in
        again=lambda workspace_id: sweep_task.apply_async(args=[str(workspace_id)]),
        start=uuid.UUID(start) if start else None,
    )
