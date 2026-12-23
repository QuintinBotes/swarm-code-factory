"""Temporal worker process entrypoint (F25).

``python -m scf_worker.temporal_main`` builds and runs a
``temporalio.worker.Worker`` registering ``scf.FeatureWorkflow``, the line
interpreter ``scf.StationWorkflow`` and every Activity on the configured task
queue. Until 0.2.0 a second worker drains the namespace and queue from before the
rename (``forge``, ``forge-feature``) under the old type names, so workflows started
there finish; none start there (:func:`build_workers`). It shares the
``apps/worker`` image/dependency closure and runs as a *second* process alongside
the Celery worker (Celery still serves FSM-backed runs and non-workflow jobs — §12).

The ``persist_transition`` Activity writes the Postgres ``workflow_run`` projection
through a session-per-call store, keeping it byte-faithful for the board timeline,
run-trace viewer, and audit log. The approval and red-team Activities are bound
to real services (``temporal_services``); every other Activity refuses until its
service is bound (ADR-0007, issue #170). ``SCF_ALLOW_FAKE_ACTIVITIES=1`` opts a
dev worker into the stand-ins in :class:`WorkflowActivities` for the unbound ones.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
from temporalio.client import Client
from temporalio.service import RPCError, RPCStatusCode
from temporalio.worker import Worker

from scf_agent.sandbox.settings import SandboxSettings
from scf_contracts import RunStatus, WorkflowRun
from scf_contracts.env import getenv
from scf_contracts.legacy_names import warn_once
from scf_db import create_session_factory
from scf_db.line_claims import release_run, renew_claims
from scf_db.models import AgentRun
from scf_db.models.runs import WorkflowRun as DbWorkflowRun
from scf_db.risk_repository import DbRiskReader
from scf_worker.approval_activity import expire_open_gates
from scf_worker.auto_approver import with_shadow_opinion
from scf_worker.clarifier import clarify_service
from scf_worker.dispatch import workspace_mirrors
from scf_worker.held_out_drafting import draft_scenarios_service
from scf_worker.line_services import line_services
from scf_worker.run_executor import check_run_executor
from scf_worker.run_lessons import queue_run_lessons
from scf_worker.run_workspace import remove_run_worktrees
from scf_worker.tasks.pm_dispatch import post_workflow_writeback
from scf_worker.temporal_services import (
    agent_run_service,
    approval_service,
    factory_gate_service,
    guard_inputs_service,
    notify_service,
    open_pr_service,
    open_station_gate_service,
    read_station_gate_service,
    red_team_service,
    run_checks_service,
    withdraw_gate_service,
)
from scf_worker.workspace_deletion import start_sweeping
from scf_workflow import WorkflowRunNotFoundError
from scf_workflow.store import SqlAlchemyWorkflowStore
from scf_workflow.temporal.activities import WorkflowActivities
from scf_workflow.temporal.client import get_temporal_client
from scf_workflow.temporal.config import TemporalSettings
from scf_workflow.temporal.payloads import CleanupInput, StationVisitRecord
from scf_workflow.temporal.worker import build_temporal_worker

logger = logging.getLogger(__name__)


class SessionPerCallStore:
    """A :class:`WorkflowStore` that opens a fresh committed session per call.

    Suitable for the Temporal worker, where each Activity invocation is an
    independent unit of work. The worker only reads and updates runs the API
    created (``persist_transition``) and records their station visits
    (``persist_station``); the run id comes from the workflow's own
    params, so each call scopes the store to that run's workspace.
    """

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    @staticmethod
    def _store_for(session: Session, run_id: uuid.UUID | None) -> SqlAlchemyWorkflowStore:
        workspace_id = session.scalar(
            select(DbWorkflowRun.workspace_id).where(DbWorkflowRun.id == run_id)
        )
        if workspace_id is None:
            raise WorkflowRunNotFoundError(run_id)
        return SqlAlchemyWorkflowStore(session, workspace_id=workspace_id)

    def create(self, run: WorkflowRun) -> WorkflowRun:
        raise NotImplementedError("runs are created by the API in their workspace")

    def get(self, run_id: uuid.UUID) -> WorkflowRun:
        with self._factory() as session:
            return self._store_for(session, run_id).get(run_id)

    def update(self, run: WorkflowRun) -> WorkflowRun:
        with self._factory() as session:
            store = self._store_for(session, run.id)
            result = store.update(run)
            if result.id is not None and result.status in _FINISHED:
                release_run(session, result.id)  # a finished run's claims hold no one (#183)
            session.commit()
        # The issue a governed run came from hears its state (#278); this never raises.
        post_workflow_writeback(self._factory, result)
        # After that write-back, a run that just ended may propose lessons (#400).
        queue_run_lessons(result.status.value, result.current_state, result.id)
        line = result.context.get("dsl_version") == "2"
        if line and result.id is not None and result.status in _FINISHED:
            # A finished line run's worktree goes; its branch stays for the pull request.
            try:
                remove_run_worktrees(_mirrors(store.workspace_id), [result.id])
            except Exception:  # never fail the transition over a cleanup
                logger.exception("removing the worktree of line run %s failed", result.id)
        return result

    def save_station_visit(self, visit: StationVisitRecord) -> None:
        with self._factory() as session:
            self._store_for(session, visit.workflow_run_id).save_station_visit(visit)
            # A moving run keeps its file claims; one that stops lets them lapse (#183).
            renew_claims(session, visit.workflow_run_id, datetime.now(UTC))
            session.commit()

    def list_station_visits(self, run_id: uuid.UUID) -> list[StationVisitRecord]:
        with self._factory() as session:
            return self._store_for(session, run_id).list_station_visits(run_id)

    def find_active_by_task(self, task_id: uuid.UUID) -> WorkflowRun | None:
        raise NotImplementedError("task lookups need a workspace; the worker has none")

    def list_by_task(self, task_id: uuid.UUID) -> list[WorkflowRun]:
        raise NotImplementedError("task lookups need a workspace; the worker has none")


#: A line run in one of these has no further use for its worktree.
_FINISHED = frozenset({RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED})


def _mirrors(workspace_id: uuid.UUID) -> list[Path]:
    """The workspace's bare mirrors on this worker."""
    root = workspace_mirrors(workspace_id)
    return [p for p in root.glob("*/*") if (p / "HEAD").is_file()] if root.is_dir() else []


#: Below the workflow's 60 s start-to-close for ``scf.cleanup_worktree``: a slow
#: cleanup reports ``False`` instead of timing out the activity and failing the cancel.
CLEANUP_BUDGET_SECONDS = 45.0


def make_cleanup_fn(factory: sessionmaker[Session]) -> Callable[[CleanupInput], bool]:
    """The ``scf.cleanup_worktree`` body, run when a run is cancelled.

    It removes the worktrees the run's agents left and expires the gate requests
    still pending for the run, as whoever cancelled it (spec K §4.11): a request
    the workflow opened after the API's own expiry would otherwise stay open.
    Idempotent (nothing left is a no-op). Any failure (database, git, disk) is
    logged and reported as ``False``, never raised: a cleanup problem must not
    turn a cancel into a failed run.
    """

    def _cleanup(inp: CleanupInput) -> bool:
        deadline = time.monotonic() + CLEANUP_BUDGET_SECONDS
        try:
            with factory() as session:
                agent_runs = session.scalars(
                    select(AgentRun.id).where(
                        AgentRun.workflow_run_id == inp.workflow_run_id,
                        AgentRun.workspace_id == inp.workspace_id,
                    )
                ).all()
            # A line run's own worktree is on its branch, named for the workflow run (#181).
            run_ids = [*agent_runs, inp.workflow_run_id]
            remove_run_worktrees(_mirrors(inp.workspace_id), run_ids, deadline=deadline)
        except Exception:
            logger.exception("cleanup_worktree for run %s failed", inp.workflow_run_id)
            cleaned = False
        else:
            cleaned = True
        try:
            expire_open_gates(
                factory,
                workflow_run_id=inp.workflow_run_id,
                workspace_id=inp.workspace_id,
                actor=inp.actor,
            )
        except Exception:
            logger.exception("expiring the open gates of run %s failed", inp.workflow_run_id)
            return False
        return cleaned

    return _cleanup


def build_activities(factory: sessionmaker[Session] | None = None) -> WorkflowActivities:
    """Build the worker's Activities over a DB-backed projection store.

    ``scf.create_approval`` is wired to the real approval service (spec K
    P0): a Temporal feature run opens its spec/plan/pr gate requests in
    Postgres instead of failing at the first gate. ``scf.run_red_team_scan``
    records the run's verdict (issue #170). ``scf.cleanup_worktree`` is bound
    too, so cancelling a run reaches ``cancelled`` (spec K §4.11). Issue #250 binds
    ``scf.load_guard_inputs``, ``scf.run_agent`` and ``scf.pause_and_notify``;
    #251 binds ``scf.run_checks`` and #252 the pull request (opened once).
    ``scf.resume_agent`` still refuses, and so does ``scf.run_agent`` for a line's
    agent station. #181 binds a body for every line service in the catalog. A human
    station's gate is opened and read through the approval tables (#180).
    """
    factory = factory or create_session_factory()
    return WorkflowActivities(
        store=SessionPerCallStore(factory),
        guard_inputs_fn=guard_inputs_service(factory),
        factory_paused_fn=factory_gate_service(factory),
        run_agent_fn=agent_run_service(factory),
        notify_fn=notify_service(factory),
        run_checks_fn=run_checks_service(factory, risk=DbRiskReader(factory)),
        open_pr_fn=open_pr_service(factory),
        service_bodies=line_services(factory),
        approval_fn=with_shadow_opinion(factory, approval_service(factory)),
        withdraw_gate_fn=withdraw_gate_service(factory),
        red_team_fn=red_team_service(factory),
        draft_scenarios_fn=draft_scenarios_service(factory),
        clarify_fn=clarify_service(factory),
        cleanup_fn=make_cleanup_fn(factory),
        open_station_gate_fn=open_station_gate_service(factory),
        read_station_gate_fn=read_station_gate_service(factory),
        allow_fakes=getenv("SCF_ALLOW_FAKE_ACTIVITIES") == "1",
    )


async def namespace_exists(client: Client, namespace: str) -> bool:
    """Whether ``namespace`` is registered on the cluster ``client`` talks to."""
    try:
        await client.workflow_service.describe_namespace(
            DescribeNamespaceRequest(namespace=namespace)
        )
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            return False
        raise
    return True


async def build_workers(
    settings: TemporalSettings,
    activities: WorkflowActivities,
    connect: Callable[[TemporalSettings], Awaitable[Client]] = get_temporal_client,
) -> list[Worker]:
    """The worker for the current namespace and queue, and one draining the old ones.

    The old namespace and queue (``temporal_legacy_*``) hold workflows started before
    the rename, under the ``forge.*`` type names. Until 0.2.0 they are polled so those
    workflows finish; a fresh install, which never had the old namespace, gets no such
    worker. An install that kept the old names (``TEMPORAL_NAMESPACE=forge`` and
    ``TEMPORAL_TASK_QUEUE=forge-feature``) has one worker registering both sets.
    """
    client = await connect(settings)
    legacy = settings.legacy
    both = bool(settings.temporal_legacy_namespace) and legacy is None
    workers = [
        build_temporal_worker(
            client, activities, task_queue=settings.temporal_task_queue, legacy=both
        )
    ]
    if legacy is None:
        return workers
    legacy_client = await connect(legacy)
    if not await namespace_exists(legacy_client, legacy.temporal_namespace):
        logger.info("no pre-rename namespace %r to drain", legacy.temporal_namespace)
        return workers
    warn_once(
        f"Temporal namespace {legacy.temporal_namespace!r} "
        f"(task queue {legacy.temporal_task_queue!r})",
        f"{settings.temporal_namespace!r} ({settings.temporal_task_queue!r}); "
        "this worker drains it, set TEMPORAL_LEGACY_NAMESPACE= once it is empty",
    )
    workers.append(
        build_temporal_worker(
            legacy_client,
            activities,
            task_queue=legacy.temporal_task_queue,
            current=False,
            legacy=True,
        )
    )
    return workers


async def run(settings: TemporalSettings | None = None) -> None:
    settings = settings or TemporalSettings()
    workers = await build_workers(settings, build_activities())
    await asyncio.gather(*(worker.run() for worker in workers))


def main() -> None:
    check_run_executor()  # refuses to start on one the settings cannot serve (#239)
    # Refuses to start on an unknown tier, or worktree outside development (#184).
    SandboxSettings.from_env()
    start_sweeping()
    asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    main()
