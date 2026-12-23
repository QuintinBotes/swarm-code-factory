"""#514: an inline run's outcome write is retried, and a sweeper fails runs left open."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

import scf_worker.agent_runner as agent_runner_module
import scf_worker.launched_runs as launched_runs
import scf_worker.multi_agent as multi_agent
from scf_contracts import AgentObjective, AgentRunResult, RunStatus
from scf_db.base import Base
from scf_db.models import AgentRun, ExternalRun, Project, Task, TaskStatus, Workspace
from scf_db.models import WorkflowRun as DbWorkflowRun
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_worker.beat import BEAT_SCHEDULE, STALE_INLINE_SWEEP_TASK
from scf_worker.celery_app import celery_app
from scf_worker.launched_runs import STALE_INLINE_RUN, sweep_stale_inline_runs
from scf_worker.run_record import EXECUTOR_KEY
from scf_worker.tasks.external_runs import expire_external_run_leases

WS = uuid.UUID("00000000-0000-0000-0000-000000000514")


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    for module in (launched_runs, agent_runner_module):
        monkeypatch.setattr(module, "create_session_factory", lambda: session_factory)
    monkeypatch.setattr(agent_runner_module, "OUTCOME_RETRY_DELAY_S", 0.0)
    with session_factory() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.commit()
    yield session_factory
    engine.dispose()


def _run(factory: sessionmaker[Session], **fields: object) -> uuid.UUID:
    with factory() as s:
        run = AgentRun(workspace_id=WS, **fields)
        s.add(run)
        s.commit()
        return run.id


def _row(factory: sessionmaker[Session], run_id: uuid.UUID) -> AgentRun:
    with factory() as s:
        row = s.get(AgentRun, run_id)
        assert row is not None
        return row


def test_a_failed_outcome_write_is_retried_until_it_lands(factory) -> None:
    run_id = _run(factory)
    calls = []

    def flaky() -> Session:
        calls.append(1)
        if len(calls) < 3:
            raise ConnectionError("too many clients")
        return factory()

    result = AgentRunResult(run_id=run_id, status=RunStatus.SUCCEEDED)
    agent_runner_module._record_run_outcome(run_id, WS, result, session_factory=flaky)

    assert len(calls) == 3
    row = _row(factory, run_id)
    assert row.status is DbRunStatus.SUCCEEDED and row.completed_at is not None


def test_a_final_outcome_write_failure_is_logged_with_the_run_id(
    factory, caplog: pytest.LogCaptureFixture
) -> None:
    run_id = _run(factory)

    def down() -> Session:
        raise ConnectionError("too many clients")

    result = AgentRunResult(run_id=run_id, status=RunStatus.SUCCEEDED)
    agent_runner_module._record_run_outcome(run_id, WS, result, session_factory=down)

    assert f"failed to record the outcome of agent run {run_id} after 3 attempts" in caplog.text
    assert _row(factory, run_id).completed_at is None


def test_the_sweeper_fails_only_stale_open_inline_runs(factory) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(hours=5)
    stale_pending = _run(factory, created_at=old)
    stale_running = _run(factory, created_at=old, status=DbRunStatus.RUNNING)
    fresh = _run(factory)
    finished = _run(factory, created_at=old, status=DbRunStatus.SUCCEEDED, completed_at=old)
    launched = _run(factory, created_at=old, output={EXECUTOR_KEY: {"name": "docker"}})

    assert sweep_stale_inline_runs(now=now) == 2

    for run_id in (stale_pending, stale_running):
        row = _row(factory, run_id)
        assert row.status is DbRunStatus.FAILED
        assert row.output is not None and row.output["error"] == STALE_INLINE_RUN
        assert row.completed_at is not None
    assert _row(factory, fresh).status is DbRunStatus.PENDING
    assert _row(factory, finished).status is DbRunStatus.SUCCEEDED
    assert _row(factory, launched).status is DbRunStatus.PENDING
    assert sweep_stale_inline_runs(now=now) == 0


def test_the_staleness_timeout_is_configurable(factory, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    run_id = _run(factory, created_at=now - timedelta(minutes=10))
    assert sweep_stale_inline_runs(now=now) == 0
    monkeypatch.setenv(launched_runs.INLINE_RUN_STALE_ENV, "300")
    assert sweep_stale_inline_runs(now=now) == 1
    assert _row(factory, run_id).status is DbRunStatus.FAILED


def test_the_sweeper_is_registered_and_scheduled() -> None:
    assert STALE_INLINE_SWEEP_TASK in celery_app.tasks
    assert BEAT_SCHEDULE["agent-sweep-stale-inline-runs"]["task"] == STALE_INLINE_SWEEP_TASK


# --------------------------------------------------------------------------- #
# A run moves its task on the board (#652)                                     #
# --------------------------------------------------------------------------- #


@pytest.fixture
def task(factory: sessionmaker[Session]) -> uuid.UUID:
    with factory() as s:
        project = Project(workspace_id=WS, name="Core", key="CORE")
        s.add(project)
        s.flush()
        row = Task(
            workspace_id=WS,
            project_id=project.id,
            key="CORE-1",
            title="t",
            status=TaskStatus.READY_FOR_AGENT,
        )
        s.add(row)
        s.commit()
        return row.id


def _status(factory: sessionmaker[Session], task: uuid.UUID) -> str:
    with factory() as s:
        return s.get_one(Task, task).status.value


def _set_status(factory: sessionmaker[Session], task: uuid.UUID, status: TaskStatus) -> None:
    with factory() as s:
        s.get_one(Task, task).status = status
        s.commit()


def _end(factory: sessionmaker[Session], run_id: uuid.UUID, status: RunStatus) -> None:
    result = AgentRunResult(run_id=run_id, status=status)
    agent_runner_module._record_run_outcome(run_id, WS, result, session_factory=factory)


@pytest.mark.parametrize(
    ("ended", "board"),
    [
        (RunStatus.SUCCEEDED, "in_review"),
        (RunStatus.ESCALATED, "blocked"),
        (RunStatus.FAILED, "blocked"),
        (RunStatus.CANCELLED, "ready"),
    ],
)
def test_a_direct_run_moves_its_task_when_it_starts_and_ends(
    factory, task: uuid.UUID, ended: RunStatus, board: str
) -> None:
    run_id = _run(factory, task_id=task)
    agent_runner_module._mark_started(run_id, WS)
    assert _status(factory, task) == "in_progress"
    _end(factory, run_id, ended)
    assert _status(factory, task) == board


def test_a_status_a_person_set_stays(factory, task: uuid.UUID) -> None:
    run_id = _run(factory, task_id=task)
    agent_runner_module._mark_started(run_id, WS)
    _set_status(factory, task, TaskStatus.BACKLOG)
    agent_runner_module._mark_started(run_id, WS)  # a redelivery does not start it again
    _end(factory, run_id, RunStatus.SUCCEEDED)
    assert _status(factory, task) == "backlog"

    _set_status(factory, task, TaskStatus.IN_PROGRESS)
    _end(factory, run_id, RunStatus.FAILED)  # nor does a second outcome end it again
    assert _status(factory, task) == "in_progress"

    _set_status(factory, task, TaskStatus.DONE)
    agent_runner_module._mark_started(_run(factory, task_id=task), WS)
    assert _status(factory, task) == "done"


def test_a_workflow_runs_agent_leaves_the_task_to_the_workflow_run(
    factory, task: uuid.UUID
) -> None:
    with factory() as s:
        workflow_run = DbWorkflowRun(workspace_id=WS, task_id=task)
        s.add(workflow_run)
        s.commit()
        workflow_run_id = workflow_run.id
    run_id = _run(factory, task_id=task, workflow_run_id=workflow_run_id)
    agent_runner_module._mark_started(run_id, WS)
    assert _status(factory, task) == "ready_for_agent"
    _set_status(factory, task, TaskStatus.IN_PROGRESS)
    _end(factory, run_id, RunStatus.SUCCEEDED)
    assert _status(factory, task) == "in_progress"


def test_a_swept_run_blocks_its_task(factory, task: uuid.UUID) -> None:
    old = datetime.now(UTC) - timedelta(hours=5)
    run_id = _run(factory, task_id=task, created_at=old)
    agent_runner_module._mark_started(run_id, WS)
    assert sweep_stale_inline_runs() == 1
    assert _status(factory, task) == "blocked"


def test_a_supervised_run_moves_its_task(factory, task: uuid.UUID) -> None:
    run_id = _run(factory, task_id=task)
    multi_agent._ensure_parent_agent_run(
        factory, parent_id=run_id, workspace_id=WS, objective=AgentObjective(objective="o")
    )
    assert _status(factory, task) == "in_progress"
    result = AgentRunResult(run_id=run_id, status=RunStatus.SUCCEEDED)
    multi_agent._finalize_parent_agent_run(factory, result=result)
    assert _status(factory, task) == "in_review"


def test_a_run_for_an_external_runner_is_not_an_inline_run(factory) -> None:
    """It waits for a runner and then lives by its lease, however old it is (#208)."""
    old = datetime.now(UTC) - timedelta(days=2)
    run_id = _run(factory, created_at=old)
    with factory() as s:
        s.add(ExternalRun(workspace_id=WS, agent_run_id=run_id, started_by=uuid.uuid4()))
        s.commit()

    assert sweep_stale_inline_runs() == 0
    assert _row(factory, run_id).status is DbRunStatus.PENDING
    sweep = BEAT_SCHEDULE["agent-expire-external-run-leases"]["task"]
    assert sweep == expire_external_run_leases.name
    assert "scf_worker.tasks.external_runs" in celery_app.conf.include
