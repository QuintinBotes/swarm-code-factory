"""What the API samples for Prometheus about the whole platform (#941).

The database, Redis and Temporal, the workers, the agent runs that wait, run and end,
the workflow runs that end, and the approvals that are decided. The API samples them
because it is the one scraped service that reaches them all; the workers' own metrics
live in child processes no port serves. With several API replicas each one samples the
same things, so the rules take a maximum, not a sum.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import Engine, exists, func, or_, select, text
from sqlalchemy.orm import Session

from scf_contracts.enums import RunStopReason
from scf_db.models import AgentRun, ApprovalRequest, ExternalRun, WorkflowRun
from scf_db.models.enums import ApprovalGate, ApprovalStatus, RunStatus, WorkflowState
from scf_db.models.factory_metrics import CHANGE_CLOSED, CHANGE_LANDED
from scf_obs.metrics import RecordingMetrics, get_metrics
from scf_workflow.default_workflow import DEFAULT_WORKFLOW_NAME
from scf_workflow.editor.store import BUNDLED_LINES
from scf_workflow.incident.definition import INCIDENT_DEFINITION_NAME

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = ["HealthSampler", "RequestMetricsMiddleware"]

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 30.0
_TIMEOUT_SECONDS = 5
#: How far back a run may have started or ended and still be counted, once: the row may
#: be committed well after the time it carries.
_WINDOW = timedelta(minutes=10)
_OPEN = (RunStatus.PENDING, RunStatus.RUNNING)
#: Workflow states in which SCF itself works; the others wait for a person or are over.
_WORKING = (
    WorkflowState.SPEC_DRAFTING,
    WorkflowState.PLAN_DRAFTING,
    WorkflowState.TASK_GENERATION,
    WorkflowState.EXECUTING,
    WorkflowState.VERIFYING,
)
_ENDED = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
#: The workflows SCF ships. A workspace names its own, so those are all "custom".
_WORKFLOWS = frozenset({DEFAULT_WORKFLOW_NAME, INCIDENT_DEFINITION_NAME, *BUNDLED_LINES})
_CUSTOM = "custom"
_PROBES = frozenset({"/health", "/healthz", "/health/ready", "/readyz"})


class RequestMetricsMiddleware:
    """Counts each answered HTTP request by status code, health probes excepted."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in _PROBES:
            await self.app(scope, receive, send)
            return
        answered = False

        async def counted(message: Message) -> None:
            nonlocal answered
            if message["type"] == "http.response.start":
                answered = True
                get_metrics().record_http_request(code=str(message["status"]))
            await send(message)

        try:
            await self.app(scope, receive, counted)
        except Exception:
            if not answered:  # the server answers 500 outside this middleware
                get_metrics().record_http_request(code="500")
            raise


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class HealthSampler:
    """Samples every ``INTERVAL_SECONDS`` on a thread of its own until :meth:`stop`."""

    def __init__(self, metrics: RecordingMetrics, engine: Engine) -> None:
        self._metrics = metrics
        self._engine = engine
        self._since = datetime.now(UTC)
        self._started: set[uuid.UUID] = set()
        self._ended: set[uuid.UUID] = set()
        self._workflows: set[uuid.UUID] = set()
        self._decided: set[uuid.UUID] = set()
        self._stopped = threading.Event()
        metrics.start_run_counters()
        for workflow in (*_WORKFLOWS, _CUSTOM):
            for status in _ENDED:
                metrics.start_at_zero(
                    "scf_workflow_runs_total", workflow=workflow, terminal_state=status.value
                )
        for gate in ApprovalGate:
            for decision in ApprovalStatus:
                if decision is not ApprovalStatus.PENDING:
                    metrics.start_at_zero(
                        "scf_approval_decisions_total", gate=gate.value, decision=decision.value
                    )
        # Recorded where they happen, but shown from the start as well.
        for outcome in (CHANGE_LANDED, CHANGE_CLOSED):
            metrics.start_at_zero("scf_pr_outcomes_total", outcome=outcome)
        metrics.start_at_zero("scf_time_to_merge_seconds")
        for hit in ("true", "false"):
            metrics.start_at_zero("scf_retrieval_requests_total", hit=hit)

    def start(self) -> None:
        threading.Thread(target=self._loop, name="scf-health-sampler", daemon=True).start()

    def stop(self) -> None:
        self._stopped.set()

    def _loop(self) -> None:
        while True:
            self.sample()
            if self._stopped.wait(INTERVAL_SECONDS):
                self._engine.dispose()
                return

    def sample(self) -> None:
        """Take one sample. A check that fails says its dependency is down; none raises."""
        self._check("database", self._database)
        if self._check("redis", self._redis):  # Celery would retry a dead broker for minutes
            self._quietly(self._celery_workers)
        from scf_workflow.temporal.config import TemporalSettings

        settings = TemporalSettings()
        if settings.is_temporal:
            self._check("temporal", lambda: asyncio.run(self._temporal(settings)))
        self._set("scf_health_sampled_at_seconds", time.time())

    def _set(self, name: str, value: float, **labels: str) -> None:
        self._metrics.set_health_gauge(name, value, **labels)

    def _check(self, dependency: str, check: Callable[[], None]) -> bool:
        ok = self._quietly(check)
        self._set("scf_dependency_up", float(ok), dependency=dependency)
        return ok

    @staticmethod
    def _quietly(check: Callable[[], None]) -> bool:
        try:
            check()
        except Exception as exc:
            # The type only: a driver's message may quote the connection's address.
            logger.warning("health sample failed: %s", type(exc).__name__)
            return False
        return True

    # ---- database ---------------------------------------------------------- #

    def _database(self) -> None:
        with Session(self._engine) as session:
            if session.get_bind().dialect.name == "postgresql":
                session.execute(text("SET LOCAL statement_timeout = '5s'"))
                self._backups(session)
                used = session.execute(
                    text(
                        "SELECT sum(numbackends)::float / current_setting('max_connections')::int"
                        " FROM pg_stat_database"
                    )
                ).scalar_one()
                self._set("scf_database_connections_ratio", used)
            now = datetime.now(UTC)
            self._runs(session, now)
            self._workflows_and_approvals(session, now)

    def _workflows_and_approvals(self, session: Session, now: datetime) -> None:
        """Count each workflow run that ended and each approval that was decided, once.

        From their rows: both also happen in the workers, which nothing scrapes.
        """
        since = max(self._since, now - _WINDOW)
        # shortcut: closing a merged run sets completed_at again, so a run closed longer than
        # _WINDOW after its merge counts twice; keep the first time once closing is that slow.
        runs = session.execute(
            select(
                WorkflowRun.id,
                WorkflowRun.workflow_name,
                WorkflowRun.status,
                func.coalesce(WorkflowRun.started_at, WorkflowRun.created_at),
                WorkflowRun.completed_at,
            ).where(WorkflowRun.status.in_(_ENDED), WorkflowRun.completed_at > since)
        ).all()
        for run_id, name, status, started, completed in runs:
            if run_id not in self._workflows and completed is not None:
                self._metrics.record_workflow_terminal(
                    workflow=name if name in _WORKFLOWS else _CUSTOM,
                    terminal_state=status.value,
                    duration_seconds=max((_utc(completed) - _utc(started)).total_seconds(), 0.0),
                )
        self._workflows = {row[0] for row in runs}
        approvals = session.execute(
            select(ApprovalRequest.id, ApprovalRequest.gate, ApprovalRequest.status).where(
                ApprovalRequest.status != ApprovalStatus.PENDING,
                ApprovalRequest.decided_at > since,
            )
        ).all()
        for approval_id, gate, decision in approvals:
            if approval_id not in self._decided:
                self._metrics.record_approval_decision(gate=gate.value, decision=decision.value)
        self._decided = {row[0] for row in approvals}

    def _runs(self, session: Session, now: datetime) -> None:
        since = max(self._since, now - _WINDOW)
        ended_at = func.coalesce(AgentRun.completed_at, AgentRun.created_at)
        # shortcut: reads all of agent_run, index completed_at once that takes seconds
        rows = session.execute(
            select(
                AgentRun.id,
                AgentRun.status,
                AgentRun.skill_profile,
                AgentRun.confidence,
                AgentRun.created_at,
                AgentRun.started_at,
                AgentRun.output["stop_reason"].as_string(),
                # Ready for an external runner to take (#208). Until its base commit is
                # known, a run with a repository still waits for SCF's own worker.
                exists().where(
                    ExternalRun.agent_run_id == AgentRun.id,
                    or_(ExternalRun.repo.is_(None), ExternalRun.base_commit.is_not(None)),
                ),
            ).where(
                AgentRun.role == "primary",
                or_(AgentRun.status.in_(_OPEN), ended_at > since),
            )
        ).all()
        ages = {status: [0.0] for status in _OPEN}
        starts: set[uuid.UUID] = set()
        ends: set[uuid.UUID] = set()
        for run_id, status, profile, confidence, created, started, stop_reason, runners in rows:
            if started and _utc(started) > since:
                starts.add(run_id)
                if run_id not in self._started:
                    delay = (_utc(started) - _utc(created)).total_seconds()
                    self._metrics.record_run_start(delay_seconds=delay)
            if status in _OPEN:
                begun = started if status is RunStatus.RUNNING and started else created
                if status is RunStatus.PENDING and runners:
                    begun = now  # nothing of SCF's own is late
                ages[status].append((now - _utc(begun)).total_seconds())
                continue
            ends.add(run_id)
            if run_id not in self._ended:
                refused = stop_reason == RunStopReason.MODEL_REFUSED
                outcome = "refused" if refused else status.value
                self._metrics.record_run_end(outcome=outcome)
                self._metrics.record_agent_run(
                    status=outcome,
                    skill_profile=profile or "",
                    retries=0,
                    confidence=confidence,
                )
        self._started, self._ended = starts, ends
        for status, open_for in ages.items():
            self._set("scf_runs_open", len(open_for) - 1, state=status.value)
            self._set("scf_run_oldest_seconds", max(open_for), state=status.value)
        idle = session.scalar(
            select(func.min(WorkflowRun.updated_at)).where(
                WorkflowRun.status.in_(_OPEN), WorkflowRun.current_state.in_(_WORKING)
            )
        )
        self._set(
            "scf_run_oldest_seconds",
            (now - _utc(idle)).total_seconds() if idle else 0.0,
            state="workflow",
        )

    def _backups(self, session: Session) -> None:
        """What deploy/backup/scf-backup.sh left as settings of the database, if it ran."""
        for setting, gauge in (
            ("scf.backup_ok", "scf_backup_ok"),
            ("scf.backup_due", "scf_backup_due_timestamp_seconds"),
        ):
            value = session.scalar(select(func.current_setting(setting, True)))
            if value:
                self._set(gauge, float(value))

    # ---- Redis, workers and Temporal ---------------------------------------- #

    def _redis(self) -> None:
        import redis

        from scf_api.enqueue import WORKER_QUEUE
        from scf_api.settings import redis_url_from_env

        with redis.Redis.from_url(
            redis_url_from_env(),
            socket_timeout=_TIMEOUT_SECONDS,
            socket_connect_timeout=_TIMEOUT_SECONDS,
        ) as client:
            depth: Any = client.llen(WORKER_QUEUE)
            self._set("scf_task_queue_depth", depth)

    def _celery_workers(self) -> None:
        from scf_api.enqueue import celery_app

        self._set("scf_workers", len(celery_app().control.ping(timeout=2.0)), kind="celery")

    async def _temporal(self, settings: Any) -> None:
        from temporalio.api.enums.v1 import TaskQueueType
        from temporalio.api.taskqueue.v1 import TaskQueue
        from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest

        from scf_workflow.temporal.client import get_temporal_client

        async with asyncio.timeout(_TIMEOUT_SECONDS):
            client = await get_temporal_client(settings)
            described = await client.workflow_service.describe_task_queue(
                DescribeTaskQueueRequest(
                    namespace=settings.temporal_namespace,
                    task_queue=TaskQueue(name=settings.temporal_task_queue),
                    task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW,
                )
            )
        self._set("scf_workers", len(described.pollers), kind="temporal")
