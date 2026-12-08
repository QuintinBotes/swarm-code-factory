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
from scf_contracts import AgentRunResult, RunStatus
from scf_db.base import Base
from scf_db.models import AgentRun, Workspace
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_worker.beat import BEAT_SCHEDULE, STALE_INLINE_SWEEP_TASK
from scf_worker.celery_app import celery_app
from scf_worker.launched_runs import STALE_INLINE_RUN, sweep_stale_inline_runs
from scf_worker.run_record import EXECUTOR_KEY

WS = uuid.UUID("00000000-0000-0000-0000-000000000514")


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    monkeypatch.setattr(launched_runs, "create_session_factory", lambda: session_factory)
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
