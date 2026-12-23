"""Automation evaluation worker (F21).

* :class:`CeleryAutomationDispatcher` — the concrete :class:`AutomationDispatcher`
  board/workflow producers call post-commit; it enqueues ``evaluate_trigger``.
* :func:`evaluate_envelope` — the core consumer (testable without Celery): loads
  matching enabled rules, builds the entity snapshot, runs the pure
  :class:`AutomationEngine` with a concrete DB executor, and persists one
  ``automation_execution`` row per evaluated rule. Idempotency: a rule already
  having an execution for ``(rule_id, trigger_event_id)`` is skipped *before* its
  actions run, so redelivery is safe (side effects apply once).
* :func:`sweep_stored_triggers` — the beat backstop (#415): every trigger is an
  ``automation_trigger`` row written with its cause, so one whose message was
  lost is dispatched again, once.

Foundation deviations (noted in the slice report): the concrete executor mutates
the ``scf_db`` ``Task`` ORM rows directly (the foundation board service is
in-memory with no DB persistence and there is no ``activity_events`` table), and
status-transition legality is enforced via ``scf_board.workflow``. Soft-dep
actions (comments, notifications, workflow events) degrade to an explicit
``no_op``/``error``/``forbidden`` result and never fake success.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from functools import lru_cache, partial
from typing import Literal, Protocol

from celery.schedules import crontab
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from scf_api.observability.audit import AuditLog
from scf_api.observability.audit_db import build_audit_store
from scf_api.schemas.automations import ActionSpec, AutomationRuleCreate
from scf_api.services.automation_actions import (
    ApprovalActionHolder,
    AutomationActionAuditSink,
    HttpxWebhookSender,
    IncidentServiceDeclarer,
    MockDeployDispatcher,
    PmAdapterIssueCreator,
    SprintServiceAutoStarter,
)
from scf_api.services.pm_service import PMConnectionService
from scf_board.automation import (
    ActionContext,
    ActionResult,
    AutomationEngine,
    AutomationRuleSpecWithMeta,
    ConditionGroup,
    EntitySnapshot,
    ExternalActionExecutor,
    LoopGuard,
    TriggerSpec,
    snapshot_for_sprint,
    snapshot_for_task,
)
from scf_board.automation.schemas import (
    AddCommentAction,
    CloseLinkedSpecTasksAction,
    CreateTaskAction,
    SendNotificationAction,
    SendWorkflowEventAction,
    SetAssigneeAction,
    SetFieldAction,
    SetPriorityAction,
    SetStatusAction,
)
from scf_board.sprint_service import SprintService
from scf_board.workflow import InvalidStatusTransitionError, validate_transition
from scf_contracts import AgentObjective, Policy
from scf_contracts.automation import (
    HUMAN_GATE_EVENTS,
    AutomationActionType,
    AutomationEntityType,
    AutomationExecutionStatus,
    AutomationTriggerEnvelope,
    AutomationTriggerSource,
    AutomationTriggerType,
    DispatchRunAction,
)
from scf_contracts.enums import TaskKind, TaskStatus
from scf_contracts.env import getenv
from scf_contracts.pm import PMAdapter
from scf_db.models import (
    AutomationExecution,
    AutomationRule,
    AutomationTrigger,
    Sprint,
    Task,
    TaskDependency,
)
from scf_db.models.enums import Priority as DbPriority
from scf_db.models.enums import TaskStatus as DbTaskStatus
from scf_worker.approval_activity import build_approval_service
from scf_worker.celery_app import celery_app
from scf_worker.tasks.integration_queue import (
    AutoIntegrationDispatcher,
    github_host,
    queue_for,
    repository_policy,
)

EVALUATE_TASK = "scf.automations.evaluate_trigger"
SWEEP_TASK = "scf.automations.sweep_unprocessed_triggers"
SCHEDULED_DISPATCH_TASK = "scf.automations.dispatch_due_scheduled"

#: A processed trigger is kept this long.
TRIGGER_RETENTION = timedelta(days=30)
#: The most triggers one sweep dispatches; the rest wait for the next.
SWEEP_BATCH = 1000

#: Deterministic namespace for a scheduled tick's ``trigger_event_id`` — stable
#: per (rule, entity, minute) so a re-run of the same Beat minute dedupes via the
#: existing ``(rule_id, trigger_event_id)`` idempotency key.
_SCHEDULED_NS = uuid.UUID("f4000000-0000-0000-0000-000000000021")

#: Mutating outcomes that warrant a fan-out to the central audit log.
_MUTATING = frozenset(
    {
        AutomationExecutionStatus.SUCCEEDED,
        AutomationExecutionStatus.PARTIAL_FAILURE,
    }
)


# --------------------------------------------------------------------------- #
# Concrete DB action executor                                                  #
# --------------------------------------------------------------------------- #


class DbActionExecutor:
    """Performs automation actions against the real ``scf_db`` tables."""

    def __init__(self, session: Session, factory: sessionmaker[Session] | None = None) -> None:
        self._session = session
        self._factory = factory

    def execute(self, action: ActionSpec, ctx: ActionContext) -> ActionResult:
        task = self._session.get(Task, ctx.snapshot.entity_id)
        if task is None:
            return ActionResult(type=action.type, status="error", detail={"error": "task_missing"})

        if isinstance(action, DispatchRunAction):
            from scf_worker.tasks.pm_dispatch import dispatch_run

            if (
                ctx.envelope.entity_type != AutomationEntityType.TASK
                or task.workspace_id != ctx.envelope.workspace_id
            ):
                return ActionResult(
                    type=action.type, status="forbidden", detail={"reason": "task_missing"}
                )
            factory = self._factory or sessionmaker(bind=self._session.get_bind())
            outcome = dispatch_run(
                factory,
                task.workspace_id,
                task.id,
                action.source,
                connections=_pm_connection_service(),
            )
            return ActionResult(
                type=action.type,
                status="ok"
                if outcome.action == "dispatched"
                else "queued"
                if outcome.action == "queued"
                else "forbidden",
                detail={"reason": outcome.reason, "run_id": outcome.run_id},
            )
        if isinstance(action, SetStatusAction):
            return self._set_status(task, action.status, action.type)
        if isinstance(action, SetPriorityAction):
            task.priority = DbPriority(action.priority)
            return ActionResult(
                type=action.type, status="ok", detail={"priority": action.priority.value}
            )
        if isinstance(action, SetAssigneeAction):
            task.assignee_id = action.assignee_id
            return ActionResult(
                type=action.type,
                status="ok",
                detail={"assignee_id": str(action.assignee_id) if action.assignee_id else None},
            )
        if isinstance(action, SetFieldAction):
            return self._set_field(task, action)
        if isinstance(action, CloseLinkedSpecTasksAction):
            return self._close_linked(task, action)
        if isinstance(action, CreateTaskAction):
            return self._create_task(task, action, ctx)
        if isinstance(action, AddCommentAction):
            # No comment/timeline table in this foundation — degrade explicitly.
            return ActionResult(
                type=action.type, status="no_op", detail={"reason": "comments_unsupported"}
            )
        if isinstance(action, SendWorkflowEventAction):
            if action.event in HUMAN_GATE_EVENTS:
                return ActionResult(
                    type=action.type, status="forbidden", detail={"event": action.event}
                )
            # The FSM engine is not DB-wired in this foundation — degrade.
            return ActionResult(
                type=action.type, status="no_op", detail={"reason": "workflow_engine_unwired"}
            )
        if isinstance(action, SendNotificationAction):
            return ActionResult(
                type=action.type, status="error", detail={"error": "notifications_unavailable"}
            )
        return ActionResult(  # pragma: no cover - exhaustive above
            type=action.type, status="error", detail={"error": "unknown_action"}
        )

    def _set_status(
        self, task: Task, new_status: TaskStatus, atype: AutomationActionType
    ) -> ActionResult:
        if task.status == new_status:
            return ActionResult(type=atype, status="no_op", detail={"status": new_status.value})
        try:
            validate_transition(TaskStatus(task.status), new_status)
        except InvalidStatusTransitionError as exc:
            return ActionResult(
                type=atype,
                status="error",
                detail={"error": "status_transition_forbidden", "detail": str(exc)},
            )
        task.status = DbTaskStatus(new_status)
        return ActionResult(type=atype, status="ok", detail={"status": new_status.value})

    def _set_field(self, task: Task, action: SetFieldAction) -> ActionResult:
        value = action.value
        if action.field == "estimate":
            task.estimate = int(value) if value is not None else None
        elif action.field == "sprint_id":
            task.sprint_id = uuid.UUID(str(value)) if value else None
        elif action.field == "milestone_id":
            task.milestone_id = uuid.UUID(str(value)) if value else None
        return ActionResult(type=action.type, status="ok", detail={action.field: str(value)})

    def _close_linked(self, task: Task, action: CloseLinkedSpecTasksAction) -> ActionResult:
        if task.spec_id is None:
            return ActionResult(type=action.type, status="no_op", detail={"reason": "no_spec_link"})
        q = select(Task).where(Task.workspace_id == task.workspace_id, Task.spec_id == task.spec_id)
        if action.scope == "project":
            q = q.where(Task.project_id == task.project_id)
        closed: list[str] = []
        for sibling in self._session.execute(q).scalars():
            if action.exclude_trigger_task and sibling.id == task.id:
                continue
            if sibling.status == action.target_status:
                continue
            # Force the close (terminal target) even across non-adjacent edges:
            # the canonical "close on merge" intent overrides the default table.
            with suppress(InvalidStatusTransitionError):
                validate_transition(TaskStatus(sibling.status), action.target_status)
            sibling.status = DbTaskStatus(action.target_status)
            closed.append(str(sibling.id))
        status: Literal["ok", "no_op"] = "ok" if closed else "no_op"
        return ActionResult(type=action.type, status=status, detail={"closed_task_ids": closed})

    def _create_task(
        self, task: Task, action: CreateTaskAction, ctx: ActionContext
    ) -> ActionResult:
        title = _render_template(action.title_template, task, ctx)
        new = Task(
            workspace_id=task.workspace_id,
            project_id=task.project_id,
            key=f"AUTO-{uuid.uuid4().hex[:8]}",
            kind=TaskKind(action.kind.value),
            title=title[:512],
            status=TaskStatus.BACKLOG,
        )
        self._session.add(new)
        self._session.flush()
        return ActionResult(type=action.type, status="ok", detail={"created_task_id": str(new.id)})


def _render_template(template: str, task: Task, ctx: ActionContext) -> str:
    tokens = {
        "{{task.key}}": task.key or "",
        "{{task.title}}": task.title or "",
        "{{rule.name}}": ctx.rule_name,
    }
    out = template
    for token, value in tokens.items():
        out = out.replace(token, value)
    return out


# --------------------------------------------------------------------------- #
# F40-AUT-ACTIONS: composing ExternalActionExecutor onto DbActionExecutor      #
# --------------------------------------------------------------------------- #


@lru_cache(maxsize=1)
def _pm_connection_service() -> PMConnectionService:  # pragma: no cover - prod seam
    from scf_api.auth.service import get_auth_service

    return PMConnectionService(
        session_factory=_session_factory(), vault=get_auth_service().vault, audit=AuditLog()
    )


def _resolve_pm_adapter(
    workspace_id: uuid.UUID, project_id: uuid.UUID, provider: str
) -> PMAdapter:  # pragma: no cover - prod seam (network + DB)
    return _pm_connection_service().get_adapter_for_project(workspace_id, project_id, provider)


@lru_cache(maxsize=1)
def _automation_audit_log() -> AuditLog:  # pragma: no cover - prod seam
    """The process-wide audit log every dispatched F40 action is recorded to.

    Cached (not rebuilt per envelope) so the ``memory`` backend's entries
    actually accumulate for the life of the worker process instead of each
    evaluation writing to a throwaway store that is immediately discarded —
    the ``db`` backend (``SCF_AUDIT_BACKEND=db``) is durable across
    processes either way.
    """
    return AuditLog(build_audit_store())


def _build_executor(
    session: Session,
    session_factory: sessionmaker[Session],
    envelope: AutomationTriggerEnvelope,
    *,
    project_id: uuid.UUID,
) -> ExternalActionExecutor:
    """Compose the F40 external/incident/sprint/merge actions onto the DB executor.

    ``DbActionExecutor`` still owns the F21 action set (status/priority/field/
    comment/...); ``ExternalActionExecutor`` adds the six F40 action types
    (webhook / create-external-issue / trigger-deploy / declare-incident /
    start-sprint / auto-merge) and falls back to ``DbActionExecutor`` for
    everything else — see ``executor.py``'s module docstring. Every port here
    is a real integration except the deploy dispatcher, a documented mock: no CD
    webhook exists in this foundation yet. ``auto_merge`` goes through the
    repository's integration queue (#195), gated by the task repository's own
    policy; with none readable the secure default refuses it.
    """
    audit = AutomationActionAuditSink(_automation_audit_log(), workspace_id=envelope.workspace_id)
    issues = PmAdapterIssueCreator(
        lambda provider: _resolve_pm_adapter(envelope.workspace_id, project_id, provider)
    )
    incidents = IncidentServiceDeclarer(
        session_factory, workspace_id=envelope.workspace_id, project_id=project_id
    )
    sprints = SprintServiceAutoStarter(
        SprintService(session_factory), workspace_id=envelope.workspace_id
    )
    # #191: irreversible external actions are held as approval requests in Postgres;
    # the API runs one when a person approves it.
    holds = ApprovalActionHolder(build_approval_service(session_factory), session_factory)
    policy = _task_policy(session, envelope)
    merges = AutoIntegrationDispatcher(
        session_factory,
        policy=policy,
        host=partial(github_host, session_factory=session_factory),
        queues=partial(
            queue_for,
            session_factory=session_factory,
            host=partial(github_host, session_factory=session_factory),
        ),
    )
    return ExternalActionExecutor(
        fallback=DbActionExecutor(session, session_factory),
        policy=policy,
        webhook=HttpxWebhookSender(),
        issues=issues,
        deploys=MockDeployDispatcher(),
        incidents=incidents,
        sprints=sprints,
        merges=merges,
        audit=audit,
        holds=holds,
    )


def _task_policy(session: Session, envelope: AutomationTriggerEnvelope) -> Policy | None:
    """The policy of the triggering task's repository, read as the review gates read it."""
    if envelope.entity_type is not AutomationEntityType.TASK:
        return None
    task = session.get(Task, envelope.entity_id)
    if task is None or task.workspace_id != envelope.workspace_id:
        return None
    target = AgentObjective(objective="automation", repo_targets=task.repo_targets)
    repo = target.primary_repo_target
    if repo is None:
        return None
    return repository_policy(envelope.workspace_id, repo.repo, repo.base_branch)


def _load_entity(
    session: Session, envelope: AutomationTriggerEnvelope
) -> tuple[uuid.UUID, EntitySnapshot] | None:
    """Resolve the envelope's entity + build its snapshot.

    ``None`` means the entity is missing or foreign to the envelope's
    workspace — nothing to evaluate. A ``SPRINT`` trigger (F40 sprint
    lifecycle) resolves a ``Sprint`` row instead of a ``Task``; every other
    trigger type resolves the ``Task`` the envelope names, exactly as before.
    """
    if envelope.entity_type is AutomationEntityType.SPRINT:
        sprint = session.get(Sprint, envelope.entity_id)
        if sprint is None or sprint.workspace_id != envelope.workspace_id:
            return None
        return sprint.project_id, snapshot_for_sprint(sprint, envelope.change)

    task = session.get(Task, envelope.entity_id)
    if task is None or task.workspace_id != envelope.workspace_id:
        return None
    snapshot = snapshot_for_task(task, envelope.change, subtasks=_subtask_statuses(session, task))
    return task.project_id, snapshot


# --------------------------------------------------------------------------- #
# Rule loading + evaluation                                                    #
# --------------------------------------------------------------------------- #


def _meta_from_row(row: AutomationRule) -> AutomationRuleSpecWithMeta:
    spec = AutomationRuleCreate(
        name=row.name,
        description=row.description,
        enabled=row.enabled,
        trigger=TriggerSpec(type=row.trigger_type, config=dict(row.trigger_config or {})),
        condition=ConditionGroup.model_validate(row.condition or {}),
        actions=row.actions or [],
        run_order=row.run_order,
    )
    return AutomationRuleSpecWithMeta(
        spec=spec, id=row.id, version=row.version, enabled=row.enabled, run_order=row.run_order
    )


def _subtask_statuses(session: Session, task: Task) -> list[str]:
    """Resolve the status of every subtask of ``task`` for aggregate conditions.

    The ``Task`` model has no in-model parent/child relationship; a task's
    "subtasks" are the tasks it depends on — the ``task_dependency`` edges
    ``(task_id -> depends_on_id)`` the board service already persists. This reads
    those children's statuses so the F40 aggregate fields
    (``all_subtasks_done`` / ``subtask_count`` / ``open_subtask_count``) reflect
    the real graph rather than an attribute no ORM row carries. Returns ``[]``
    when the task has no dependencies (aggregate is vacuously "all done").
    """
    dep_ids = list(
        session.execute(
            select(TaskDependency.depends_on_id).where(
                TaskDependency.workspace_id == task.workspace_id,
                TaskDependency.task_id == task.id,
            )
        ).scalars()
    )
    if not dep_ids:
        return []
    return list(session.execute(select(Task.status).where(Task.id.in_(dep_ids))).scalars())


def _matching_rules(session: Session, env: AutomationTriggerEnvelope) -> list[AutomationRule]:
    q = select(AutomationRule).where(
        AutomationRule.workspace_id == env.workspace_id,
        AutomationRule.trigger_type == env.trigger_type,
        AutomationRule.enabled.is_(True),
    )
    rows = list(session.execute(q).scalars())
    # project_id NULL = workspace-wide; otherwise must match the envelope project.
    return [r for r in rows if r.project_id is None or r.project_id == env.project_id]


def evaluate_envelope(
    session_factory: sessionmaker[Session],
    envelope: AutomationTriggerEnvelope,
    *,
    audit_sink: Callable[[AutomationExecution], None] | None = None,
    max_depth: int | None = None,
) -> list[AutomationExecution]:
    """Evaluate ``envelope`` against matching rules; persist execution rows."""
    with session_factory() as session:
        loaded = _load_entity(session, envelope)
        if loaded is None:
            return []
        project_id, snapshot = loaded

        rule_rows = _matching_rules(session, envelope)

        # Idempotency pre-filter: skip rules already processed for this event so
        # their side effects never re-run on redelivery.
        pending: list[AutomationRule] = []
        for row in rule_rows:
            key = f"{row.id}:{envelope.trigger_event_id}"
            exists = session.scalar(
                select(AutomationExecution.id).where(AutomationExecution.idempotency_key == key)
            )
            if exists is None:
                pending.append(row)
        if not pending:
            return []

        metas = [_meta_from_row(r) for r in pending]
        engine = AutomationEngine(LoopGuard(max_depth))
        executor = _build_executor(session, session_factory, envelope, project_id=project_id)

        started = time.perf_counter()
        results = engine.evaluate(envelope, metas, executor, snapshot)
        latency_ms = int((time.perf_counter() - started) * 1000)

        # Flush the action-induced task mutations before the per-row inserts so a
        # rare idempotency race (savepoint rollback) only undoes the duplicate
        # execution row — never the task changes or sibling execution rows.
        session.flush()

        persisted: list[AutomationExecution] = []
        for result in results:
            key = f"{result.rule_id}:{envelope.trigger_event_id}"
            execution = AutomationExecution(
                workspace_id=envelope.workspace_id,
                rule_id=result.rule_id,
                rule_version=result.rule_version,
                trigger_type=envelope.trigger_type,
                trigger_event_id=envelope.trigger_event_id,
                trigger_source=envelope.trigger_source,
                entity_type=envelope.entity_type,
                entity_id=envelope.entity_id,
                status=result.status,
                condition_result=result.condition_result,
                actions_planned=[a.model_dump(mode="json") for a in result.actions_planned],
                action_results=[r.model_dump(mode="json") for r in result.action_results],
                depth=result.depth,
                causation_chain=[str(c) for c in result.causation_chain],
                error=result.error,
                latency_ms=latency_ms,
                idempotency_key=key,
            )
            try:
                with session.begin_nested():
                    session.add(execution)
                    session.flush()
            except IntegrityError:
                continue
            persisted.append(execution)

        session.commit()
        for execution in persisted:
            session.refresh(execution)
            if audit_sink is not None and execution.status in _MUTATING:
                audit_sink(execution)
        return persisted


def process_trigger(
    session_factory: sessionmaker[Session], envelope: AutomationTriggerEnvelope
) -> list[AutomationExecution]:
    """Evaluate ``envelope`` unless its stored trigger is processed already (#415).

    The row stays locked meanwhile: a second message for the same trigger waits, then
    finds it processed, or evaluates it when the first one failed.
    """
    with session_factory() as session:
        trigger = session.scalar(
            select(AutomationTrigger)
            .where(AutomationTrigger.trigger_event_id == envelope.trigger_event_id)
            .with_for_update()
        )
        if trigger is None:  # queued before triggers were stored
            return evaluate_envelope(session_factory, envelope)
        if trigger.processed_at is not None:
            return []
        executions = evaluate_envelope(session_factory, envelope)
        trigger.processed_at = datetime.now(UTC)
        session.commit()
        return executions


# --------------------------------------------------------------------------- #
# Sweeper backstop                                                             #
# --------------------------------------------------------------------------- #


def sweep_unprocessed_triggers(
    session_factory: sessionmaker[Session],
    pending_envelopes: list[AutomationTriggerEnvelope],
    *,
    dispatcher: AutomationDispatcherLike | None = None,
) -> int:
    """Re-dispatch trigger envelopes that have no matching execution row.

    :func:`sweep_stored_triggers` supplies them. Re-dispatch is safe because the
    ``(rule_id, trigger_event_id)`` unique key dedupes. Returns the number of
    envelopes re-dispatched.
    """
    redispatched = 0
    with session_factory() as session:
        for env in pending_envelopes:
            rule_rows = _matching_rules(session, env)
            if not rule_rows:
                continue
            has_unprocessed = False
            for row in rule_rows:
                key = f"{row.id}:{env.trigger_event_id}"
                exists = session.scalar(
                    select(AutomationExecution.id).where(AutomationExecution.idempotency_key == key)
                )
                if exists is None:
                    has_unprocessed = True
                    break
            if has_unprocessed:
                redispatched += 1
                if dispatcher is not None:
                    dispatcher.dispatch(env)
    return redispatched


def sweep_stored_triggers(
    session_factory: sessionmaker[Session],
    *,
    now: datetime,
    older_than: timedelta,
    dispatcher: AutomationDispatcherLike,
) -> int:
    """Dispatch, once, each stored trigger still unprocessed after ``older_than``.

    A failed dispatch leaves its row for the next sweep. Processed rows past
    :data:`TRIGGER_RETENTION` are deleted. Returns how many were dispatched.
    """
    dispatched = 0
    with session_factory() as session:
        session.execute(
            delete(AutomationTrigger).where(
                AutomationTrigger.processed_at < now - TRIGGER_RETENTION
            )
        )
        missed = session.scalars(
            select(AutomationTrigger)
            .where(
                AutomationTrigger.processed_at.is_(None),
                AutomationTrigger.swept_at.is_(None),
                AutomationTrigger.created_at < now - older_than,
            )
            .order_by(AutomationTrigger.created_at)
            .limit(SWEEP_BATCH)
            .with_for_update(skip_locked=True)
        ).all()
        try:
            for row in missed:
                envelope = AutomationTriggerEnvelope.model_validate(row.envelope)
                if sweep_unprocessed_triggers(session_factory, [envelope], dispatcher=dispatcher):
                    row.swept_at = now
                    dispatched += 1
                else:  # no rule is left to run for it
                    row.processed_at = now
        finally:  # keep what was sent, also when the broker fails halfway
            session.commit()
    return dispatched


class AutomationDispatcherLike(Protocol):  # pragma: no cover - typing aid
    def dispatch(self, envelope: AutomationTriggerEnvelope) -> None: ...


# --------------------------------------------------------------------------- #
# Scheduled (cron) trigger dispatch (F40)                                      #
# --------------------------------------------------------------------------- #


def parse_cron(expr: str) -> crontab:
    """Parse a standard 5-field cron string (``m h dom mon dow``) via Celery.

    Reuses Celery's field parser (ranges ``a-b``, steps ``*/n``, lists ``a,b``)
    rather than reimplementing one. Raises :class:`ValueError` on a malformed
    expression (wrong field count or unparseable field).
    """
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(f"cron expression must have 5 fields, got {len(parts)}: {expr!r}")
    minute, hour, day_of_month, month_of_year, day_of_week = parts
    return crontab(
        minute=minute,
        hour=hour,
        day_of_month=day_of_month,
        month_of_year=month_of_year,
        day_of_week=day_of_week,
    )


def cron_matches(expr: str, when: datetime) -> bool:
    """True iff the cron ``expr`` is due at ``when`` (minute resolution, UTC).

    Pure — the clock is supplied by the caller (the Beat task passes ``now``; tests
    pass a fake clock), so scheduled-trigger firing is deterministic and testable
    without real time. A naive ``when`` is treated as UTC.
    """
    sched = parse_cron(expr)
    if when.tzinfo is not None:
        when = when.astimezone(UTC)
    # Celery day-of-week is 0=Sunday..6=Saturday; Python isoweekday is 1=Mon..7=Sun.
    celery_dow = when.isoweekday() % 7
    return (
        when.minute in sched.minute
        and when.hour in sched.hour
        and when.day in sched.day_of_month
        and when.month in sched.month_of_year
        and celery_dow in sched.day_of_week
    )


def _scheduled_rules(session: Session) -> list[AutomationRule]:
    q = select(AutomationRule).where(
        AutomationRule.trigger_type == AutomationTriggerType.SCHEDULED,
        AutomationRule.enabled.is_(True),
    )
    return list(session.execute(q).scalars())


def _scope_tasks(session: Session, rule: AutomationRule) -> list[Task]:
    q = select(Task).where(Task.workspace_id == rule.workspace_id)
    if rule.project_id is not None:
        q = q.where(Task.project_id == rule.project_id)
    return list(session.execute(q).scalars())


def dispatch_due_scheduled_automations(
    session_factory: sessionmaker[Session],
    *,
    now: datetime,
    dispatcher: AutomationDispatcherLike,
) -> int:
    """Dispatch a trigger envelope for every SCHEDULED rule due at ``now``.

    Each due rule fans out to the tasks in its scope (workspace-wide, or the
    rule's project). The ``trigger_event_id`` is deterministic per
    ``(rule, task, minute)`` so a re-run of the same Beat minute is deduped by the
    existing idempotency key and never double-fires. Returns the number of
    envelopes dispatched.

    The Celery Beat wiring (``beat.py``) drives this each minute; the actual rule
    evaluation still runs through :func:`evaluate_envelope`, so all condition /
    loop-guard / audit guarantees apply unchanged to scheduled firings.
    """
    floor = now.astimezone(UTC) if now.tzinfo else now
    minute_key = floor.replace(second=0, microsecond=0).isoformat()
    due_envelopes: list[AutomationTriggerEnvelope] = []
    with session_factory() as session:
        for rule in _scheduled_rules(session):
            cron = (rule.trigger_config or {}).get("cron")
            if not isinstance(cron, str):
                continue
            try:
                due = cron_matches(cron, now)
            except ValueError:
                # A malformed cron persisted in ONE tenant's rule must never abort
                # the whole minute's dispatch and deny scheduled service to every
                # other tenant — skip this rule (fault isolation) and keep going.
                continue
            if not due:
                continue
            for task in _scope_tasks(session, rule):
                event_id = uuid.uuid5(_SCHEDULED_NS, f"{rule.id}:{task.id}:{minute_key}")
                envelope = AutomationTriggerEnvelope(
                    trigger_type=AutomationTriggerType.SCHEDULED,
                    trigger_source=AutomationTriggerSource.SCHEDULER,
                    trigger_event_id=event_id,
                    workspace_id=rule.workspace_id,
                    project_id=task.project_id,
                    entity_type=AutomationEntityType.TASK,
                    entity_id=task.id,
                    change={"scheduled_at": minute_key},
                )
                with suppress(IntegrityError), session.begin_nested():  # stored already this minute
                    session.add(
                        AutomationTrigger(
                            workspace_id=envelope.workspace_id,
                            trigger_event_id=event_id,
                            envelope=envelope.model_dump(mode="json"),
                        )
                    )
                due_envelopes.append(envelope)
        session.commit()
    for envelope in due_envelopes:
        dispatcher.dispatch(envelope)
    return len(due_envelopes)


# --------------------------------------------------------------------------- #
# Celery wiring                                                                #
# --------------------------------------------------------------------------- #


class CeleryAutomationDispatcher:
    """Concrete :class:`scf_contracts.AutomationDispatcher`: enqueues on Celery."""

    def dispatch(self, envelope: AutomationTriggerEnvelope) -> None:
        celery_app.send_task(EVALUATE_TASK, args=[envelope.model_dump(mode="json")])


def _session_factory() -> sessionmaker[Session]:  # pragma: no cover - prod seam
    from scf_db import create_db_engine, create_session_factory, get_database_url

    return create_session_factory(create_db_engine(get_database_url()))


def evaluate_trigger_task(envelope: dict) -> int:  # pragma: no cover - prod seam
    """Celery task body: evaluate one trigger envelope."""
    env = AutomationTriggerEnvelope.model_validate(envelope)
    rows = process_trigger(_session_factory(), env)
    return len(rows)


def dispatch_due_scheduled_task() -> int:  # pragma: no cover - prod seam
    """Celery task body: dispatch every SCHEDULED rule due this minute.

    Driven by the ``automation-dispatch-due-scheduled`` Beat entry (``beat.py``)
    at minute resolution. The clock is ``now`` in UTC; each fan-out envelope is
    evaluated by :func:`evaluate_trigger_task` through the normal engine path.
    """
    return dispatch_due_scheduled_automations(
        _session_factory(),
        now=datetime.now(UTC),
        dispatcher=CeleryAutomationDispatcher(),
    )


def sweep_unprocessed_triggers_task() -> int:
    """Celery task body: dispatch the stored triggers whose message was lost (#415)."""
    age = float(getenv("SCF_AUTOMATION_SWEEP_AFTER_SECONDS", "300"))
    return sweep_stored_triggers(
        _session_factory(),
        now=datetime.now(UTC),
        older_than=timedelta(seconds=age),
        dispatcher=CeleryAutomationDispatcher(),
    )


def register_automation_tasks() -> None:
    """Register the automation Celery tasks (idempotent)."""
    celery_app.task(name=EVALUATE_TASK)(evaluate_trigger_task)
    celery_app.task(name=SCHEDULED_DISPATCH_TASK)(dispatch_due_scheduled_task)
    celery_app.task(name=SWEEP_TASK)(sweep_unprocessed_triggers_task)


register_automation_tasks()


__all__ = [
    "EVALUATE_TASK",
    "SCHEDULED_DISPATCH_TASK",
    "SWEEP_TASK",
    "AutomationDispatcherLike",
    "CeleryAutomationDispatcher",
    "DbActionExecutor",
    "cron_matches",
    "dispatch_due_scheduled_automations",
    "dispatch_due_scheduled_task",
    "evaluate_envelope",
    "evaluate_trigger_task",
    "parse_cron",
    "process_trigger",
    "register_automation_tasks",
    "sweep_stored_triggers",
    "sweep_unprocessed_triggers",
    "sweep_unprocessed_triggers_task",
]
