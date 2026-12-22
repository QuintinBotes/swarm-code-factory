"""Resolve dispatch_run from stored board and check evidence, never webhook hints (#628)."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services import autonomy, repairs
from scf_api.services.agent_dispatch import session_analytics
from scf_api.services.audit import SqlAuditWriter
from scf_api.services.pm_service import PMConnectionService
from scf_contracts.audit import AuditEvent
from scf_contracts.automation import IntakeSettings, IntakeSource
from scf_contracts.run_context import CHECKS_KEY
from scf_db.factory_pause import autonomy_stopped, target_repos
from scf_db.models import (
    AgentRun,
    AuditLog,
    RepositoryAutonomy,
    RepositoryConnection,
    Task,
    Workspace,
)
from scf_db.models.enums import RunStatus, TaskStatus
from scf_db.models.pm import PMConnection, PMDispatchPause, PMDispatchQueueEntry, PMTaskLink
from scf_db.models.runs import WorkflowRun

logger = logging.getLogger(__name__)


class IntakeItem(BaseModel):
    task_id: uuid.UUID
    source: IntakeSource
    trigger: str
    repair: repairs.RepairProposal | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def delivery_id(self) -> str:
        if self.repair:
            return self.repair.delivery_id
        # A dependency update also marked ready is still just one item.
        event = self.trigger if self.source == IntakeSource.FLAKY_CHECK else "tracker"
        return f"scf:intake:{uuid.uuid5(self.task_id, event)}"


def settings(session: Session, workspace_id: uuid.UUID) -> IntakeSettings:
    workspace = session.get(Workspace, workspace_id)
    try:
        return IntakeSettings.model_validate(
            workspace.settings.get("intake", {}) if workspace else {}
        )
    except ValidationError:
        logger.error("Invalid intake settings for workspace %s", workspace_id)
        return IntakeSettings()


def dependency_label(labels: list[str]) -> str | None:
    return next(
        (
            label
            for label in labels
            if isinstance(label, str) and label.lower() in {"dependencies", "dependency-update"}
        ),
        None,
    )


def evidence(session: Session, task: Task, source: IntakeSource) -> IntakeItem | None:
    """Only explicit agent readiness qualifies. Sync maps ordinary open issues to READY."""
    if task.status in (TaskStatus.BLOCKED, TaskStatus.CANCELLED):
        return None
    if source == IntakeSource.REPAIR:
        if found := repairs.pending(session, task):
            repair, evidence_text = found
            return IntakeItem(task_id=task.id, source=source, trigger=evidence_text, repair=repair)
        return None
    if task.status == TaskStatus.DONE:
        return None
    if source == IntakeSource.TRACKER_READY and task.status == TaskStatus.READY_FOR_AGENT:
        return IntakeItem(task_id=task.id, source=source, trigger="ready_for_agent")
    if source == IntakeSource.DEPENDENCY_UPDATE and (label := dependency_label(task.labels)):
        return IntakeItem(task_id=task.id, source=source, trigger=label)
    if source != IntakeSource.FLAKY_CHECK:
        return None

    # Only the last settled run can request a follow-up. Never recursively
    # dispatch a follow-up from the flaky check it was itself trying to fix.
    run = session.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.workspace_id == task.workspace_id, WorkflowRun.task_id == task.id)
        .order_by(WorkflowRun.created_at.desc(), WorkflowRun.id.desc())
        .limit(1)
    )
    if run is None or run.status not in (RunStatus.SUCCEEDED, RunStatus.FAILED):
        return None
    previous = (run.context.get("trigger") or {}).get("intake") or {}
    if previous.get("source") == IntakeSource.FLAKY_CHECK:
        return None
    attempts = run.context.get(CHECKS_KEY) or []
    number = max((a.get("attempt", 0) for a in attempts), default=0)
    flaky = [
        c["id"]
        for a in attempts
        if a.get("attempt", 0) == number  # one per repository
        for c in a.get("checks", [])
        if c.get("outcome") == "flaky" and c.get("source", "gate") == "gate" and c.get("id")
    ]
    if not flaky:
        return None
    return IntakeItem(
        task_id=task.id,
        source=source,
        trigger=f"workflow {run.id}, flaky checks {', '.join(flaky)}",
    )


def already_started(session: Session, workspace_id: uuid.UUID, item: IntakeItem) -> bool:
    # Unlike a one-shot webhook, an item may still be ready months later.
    for model, key in (
        (AgentRun, AgentRun.inputs[("context", "intake", "id")]),
        (WorkflowRun, WorkflowRun.context[("trigger", "intake", "id")]),
    ):
        if session.scalar(
            select(model.id)
            .where(
                model.workspace_id == workspace_id,
                model.task_id == item.task_id,
                key.as_string() == item.delivery_id,
            )
            .limit(1)
        ):
            return True
    return False


def daily_starts(session: Session, workspace_id: uuid.UUID, repo: str, now: datetime) -> int:
    """Count roots across both backends and every board routed to this repository."""
    start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    direct = (
        select(func.count())
        .select_from(AgentRun)
        .where(
            AgentRun.workspace_id == workspace_id,
            AgentRun.workflow_run_id.is_(None),
            AgentRun.created_at >= start,
            AgentRun.created_at < end,
            AgentRun.inputs[("context", "intake", "repository")].as_string() == repo.lower(),
        )
    )
    governed = (
        select(func.count())
        .select_from(WorkflowRun)
        .where(
            WorkflowRun.workspace_id == workspace_id,
            WorkflowRun.created_at >= start,
            WorkflowRun.created_at < end,
            WorkflowRun.context[("trigger", "intake", "repository")].as_string() == repo.lower(),
        )
    )
    return (session.scalar(direct) or 0) + (session.scalar(governed) or 0)


def refusal(
    session: Session, connection: PMConnection, repo: str, item: IntakeItem, external_id: str
) -> str | None:
    """Under the connection lock, serialize the daily check through the run commit."""
    ws = connection.workspace_id
    session.execute(
        select(RepositoryAutonomy.id)
        .join(
            RepositoryConnection,
            RepositoryConnection.id == RepositoryAutonomy.repository_connection_id,
        )
        .where(
            RepositoryAutonomy.workspace_id == ws,
            RepositoryAutonomy.path_area == "",
            RepositoryConnection.workspace_id == ws,
            func.lower(RepositoryConnection.name) == repo.lower(),
        )
        .with_for_update(of=RepositoryAutonomy)
    )
    if autonomy_stopped(session, ws, [repo]):
        return "autonomy_stopped"
    if session.scalar(select(PMDispatchPause.id).where(PMDispatchPause.workspace_id == ws)):
        return "dispatch_paused"
    if autonomy.effective_level(session, ws, repo) not in (autonomy.EXCEPTION_ONLY, autonomy.DARK):
        return "supervised: dispatch_run requires exception_only or dark"
    policy = settings(session, ws)
    if item.source not in policy.sources:
        return "intake_source_disabled"
    task = session.scalar(
        select(Task)
        .join(PMTaskLink, PMTaskLink.scf_task_id == Task.id)
        .where(
            PMTaskLink.workspace_id == ws,
            PMTaskLink.connection_id == connection.id,
            PMTaskLink.external_id == external_id,
            Task.id == item.task_id,
            Task.workspace_id == ws,
        )
    )
    if task is None or task.project_id != connection.project_id:
        return "no_board_task"
    if item.repair and repo.lower() != item.repair.repository.lower():
        return "task_repository_mismatch"
    if any(name.lower() != repo.lower() for name in target_repos(task.repo_targets)):
        return "task_repository_mismatch"
    if evidence(session, task, item.source) != item:
        return "intake_evidence_changed"
    if already_started(session, ws, item):
        return "already_dispatched"
    hold = session_analytics(session).automatic_start_hold(
        workspace_id=ws, project_id=task.project_id, repository=repo, task_id=task.id
    )
    if hold is not None:
        return hold.reason
    if daily_starts(session, ws, repo, datetime.now(UTC)) >= policy.daily_cap:
        return "repository_daily_cap_reached"
    return None


def record_refusal(
    factory: sessionmaker[Session], workspace_id: uuid.UUID, item: IntakeItem, reason: str
) -> None:
    """Keep the reason visible without appending the same refusal every sweep."""
    with factory() as session:
        last = session.scalar(
            select(AuditLog)
            .where(
                AuditLog.workspace_id == workspace_id,
                AuditLog.target_id == item.task_id,
                AuditLog.action == "autonomy.intake_refused",
            )
            .order_by(AuditLog.seq.desc())
            .limit(1)
        )
        details = item.model_dump(mode="json")
        if last and last.reason == reason and last.details == details:
            return
        SqlAuditWriter(session).emit(
            AuditEvent(
                workspace_id=workspace_id,
                actor_type="system",
                action="autonomy.intake_refused",
                target_type="task",
                target_id=item.task_id,
                result="refused",
                reason=reason,
                details=details,
            )
        )
        session.commit()


def sweep(factory: sessionmaker[Session], connections: PMConnectionService) -> int:
    """Discover eligible linked items for configured workspaces, oldest first."""
    from scf_worker.tasks.pm_dispatch import dispatch_run, start_next_queued

    with factory() as session:
        ids = session.scalars(
            select(Workspace.id).where(Workspace.settings["intake"].as_string().is_not(None))
        ).all()
    started = 0
    for workspace_id in ids:
        with factory() as session:
            sources = settings(session, workspace_id).sources
            if not sources:
                continue
            repair_tasks: set[uuid.UUID] = set()
            if IntakeSource.REPAIR in sources:
                repair_tasks = repairs.reconcile(session, workspace_id)
                session.commit()
            waiting = set(
                session.scalars(
                    select(PMDispatchQueueEntry.delivery_id).where(
                        PMDispatchQueueEntry.workspace_id == workspace_id,
                        PMDispatchQueueEntry.dropped_at.is_(None),
                    )
                )
            )
            tasks = session.scalars(
                select(Task)
                .join(PMTaskLink, PMTaskLink.scf_task_id == Task.id)
                .where(
                    Task.workspace_id == workspace_id,
                    PMTaskLink.workspace_id == workspace_id,
                    or_(
                        Task.id.in_(repair_tasks),
                        Task.status.not_in(
                            [TaskStatus.DONE, TaskStatus.BLOCKED, TaskStatus.CANCELLED]
                        ),
                    ),
                )
                .order_by(Task.updated_at, Task.id)
            ).unique()
            items = [
                item
                for task in tasks
                for source in dict.fromkeys(sources)
                if source != IntakeSource.REPAIR or task.id in repair_tasks
                if (item := evidence(session, task, source))
                and item.delivery_id not in waiting
                and not already_started(session, workspace_id, item)
            ]
        for item in items:
            try:
                dispatch_run(
                    factory,
                    workspace_id,
                    item.task_id,
                    item.source,
                    connections=connections,
                    stage=True,
                )
            except Exception:
                logger.exception("Could not evaluate intake for task %s", item.task_id)
        # Stage a batch before picking any starts, so every issue (including
        # waiting label deliveries) competes in the existing priority order.
        with factory() as session:
            boards = session.scalars(
                select(PMDispatchQueueEntry.connection_id)
                .where(
                    PMDispatchQueueEntry.workspace_id == workspace_id,
                    PMDispatchQueueEntry.dropped_at.is_(None),
                    PMDispatchQueueEntry.delivery_id.startswith("scf:intake:"),
                )
                .distinct()
            ).all()
        for board in boards:
            try:
                while (
                    start_next_queued(factory, connection_id=board, connections=connections).action
                    == "dispatched"
                ):
                    started += 1
            except Exception:
                logger.exception("Could not resume intake for board %s", board)
    return started
