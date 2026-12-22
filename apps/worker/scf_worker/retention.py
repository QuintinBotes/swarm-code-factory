"""Delete what a workspace keeps no longer (#949): run logs, and unused search content.

``scf.retention.sweep`` runs daily, and does nothing in a workspace without a
``workspace_retention`` row. Of a finished run it deletes the logs only: its events, its
recordings and its steps. The run, its result and what proves it (approvals,
attestations, risk, costs, the audit log) stay.
"""

from __future__ import annotations

import logging
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import CursorResult, delete, inspect, or_, select, update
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
from scf_worker.celery_app import celery_app

__all__ = ["RETENTION_TASK", "delete_index", "delete_run_logs", "sweep"]

logger = logging.getLogger("scf.retention")

RETENTION_TASK = "scf.retention.sweep"
TIME_LIMIT = 4 * 3600
#: Runs, or recordings, per transaction.
_PAGE = 200
#: The source of the documents people add by hand (#777): no sync would fill it again.
_ADDED_URI = "scf:added"
_OPEN = (RunStatus.PENDING, RunStatus.RUNNING)


def delete_run_logs(
    factory: sessionmaker[Session], workspace_id: uuid.UUID, before: datetime, counts: Counter[str]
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
            session.commit()
        counts.update(runs=len(runs), events=events, recordings=deleted)


def delete_index(
    factory: sessionmaker[Session], workspace_id: uuid.UUID, before: datetime, counts: Counter[str]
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
    # The commit that a push's sync (#948) reads the changes since.
    # shortcut: the column arrives with #948; name it plainly once that is on main.
    forgotten = {
        c.key: None for c in inspect(KnowledgeSource).columns if c.key == "last_synced_commit"
    }
    for source_id in due:
        if forgotten:  # first and for good: a stop halfway must not leave it either
            with factory() as session:
                session.execute(
                    update(KnowledgeSource)
                    .where(KnowledgeSource.id == source_id, *unused)
                    .values(**forgotten)
                    .execution_options(synchronize_session=False)
                )
                session.commit()
        with factory() as session:
            # Holds back a sync's start, which locks the source, but no request for one.
            held = session.scalar(
                select(KnowledgeSource.id)
                .where(KnowledgeSource.id == source_id, *unused)
                .with_for_update(key_share=True, skip_locked=True)
            )
            if held is None:
                continue  # synced or deleted since
            chunks = store.delete_chunks(str(source_id))
            purge_index(factory, source_id)
        store.refresh_counts(str(source_id))
        counts.update(sources=1, chunks=chunks)


def sweep(factory: sessionmaker[Session], *, now: datetime) -> dict[str, dict[str, int]]:
    """Apply every workspace's retention; what was deleted, by workspace."""
    with factory() as session:
        settings = session.scalars(select(WorkspaceRetention)).all()
    moment = now.astimezone(UTC).replace(tzinfo=None)  # as the finishing times are stored
    done: dict[str, dict[str, int]] = {}
    failed: list[str] = []
    for setting in settings:
        workspace_id = setting.workspace_id
        counts: Counter[str] = Counter()
        try:
            if setting.run_log_days is not None:
                before = moment - timedelta(days=setting.run_log_days)
                delete_run_logs(factory, workspace_id, before, counts)
            if setting.index_days is not None:
                before = moment - timedelta(days=setting.index_days)
                delete_index(factory, workspace_id, before, counts)
        except SoftTimeLimitExceeded:
            raise
        except Exception:  # must not stop the other workspaces' retention
            logger.exception("retention failed in workspace %s", workspace_id)
            failed.append(str(workspace_id))
        if counts:
            done[str(workspace_id)] = dict(counts)
            with factory() as session:
                SqlAuditWriter(session).emit(
                    AuditEvent(
                        workspace_id=workspace_id,
                        action="workspace.retention_applied",
                        target_type="workspace",
                        target_id=workspace_id,
                        details=dict(counts),
                    )
                )
                session.commit()
    if failed:
        raise RuntimeError(f"retention failed in {len(failed)} workspaces: {', '.join(failed)}")
    return done


@celery_app.task(name=RETENTION_TASK, soft_time_limit=TIME_LIMIT, time_limit=TIME_LIMIT + 60)
def sweep_task() -> dict[str, dict[str, int]]:
    """Celery entrypoint, on the beat once a day."""
    return sweep(create_session_factory(), now=datetime.now(UTC))
