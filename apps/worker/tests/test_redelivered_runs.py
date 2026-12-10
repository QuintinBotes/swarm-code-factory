"""#806: a message delivered again, because its worker died or it is retried, isn't dropped."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from celery.exceptions import Retry
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

import scf_worker.agent_runner as agent_runner_module
import scf_worker.reliability as reliability
from scf_contracts import AgentRunResult, RunStatus
from scf_db.base import Base
from scf_db.models import AgentRun, Workspace
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_worker.agent_runner import WORKER_LOST, run_agent_task
from scf_worker.reliability import InMemoryDedupBackend, TransientError, set_dedup_backend

WS = uuid.UUID("00000000-0000-0000-0000-000000000806")


@pytest.fixture
def dedup() -> Iterator[InMemoryDedupBackend]:
    backend = InMemoryDedupBackend()
    set_dedup_backend(backend)
    yield backend
    set_dedup_backend(None)


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    monkeypatch.setattr(agent_runner_module, "create_session_factory", lambda: session_factory)
    with session_factory() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.commit()
    yield session_factory
    engine.dispose()


def _run(factory: sessionmaker[Session], status: DbRunStatus) -> tuple[uuid.UUID, dict[str, Any]]:
    with factory() as s:
        run = AgentRun(workspace_id=WS, status=status)
        s.add(run)
        s.commit()
        context = {"agent_run_id": str(run.id), "workspace_id": str(WS)}
        return run.id, {"objective": "do the thing", "context": context}


def _deliver(payload: dict[str, Any]) -> dict[str, Any]:
    """The task as a worker runs it, not called directly."""
    key = payload["context"]["agent_run_id"]
    return run_agent_task.apply(args=[payload], kwargs={"idempotency_key": key}).get()


def test_a_run_its_worker_died_in_is_failed_by_the_next_delivery(
    factory, dedup, monkeypatch: pytest.MonkeyPatch
) -> None:
    def ran(*_a: object, **_k: object) -> None:
        raise AssertionError("the run started again")

    monkeypatch.setattr(agent_runner_module, "run_agent_objective", ran)
    run_id, payload = _run(factory, DbRunStatus.RUNNING)  # started, and its claim has lapsed

    result = _deliver(payload)

    assert result["status"] == "failed" and result["error"] == WORKER_LOST
    with factory() as s:
        row = s.get(AgentRun, run_id)
        assert row is not None and row.status is DbRunStatus.FAILED
        assert row.completed_at is not None and row.output["error"] == WORKER_LOST


def test_a_run_its_worker_died_before_starting_is_run(
    factory, dedup, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, payload = _run(factory, DbRunStatus.PENDING)
    ran = AgentRunResult(status=RunStatus.SUCCEEDED)
    monkeypatch.setattr(agent_runner_module, "run_agent_objective", lambda o: (ran, o))

    assert _deliver(payload)["status"] == "succeeded"
    assert _deliver(payload)["deduplicated"] is True  # an ended run's message is dropped


def test_a_retry_of_a_transient_error_runs(factory, dedup, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def flaky(objective: Any) -> tuple[AgentRunResult, Any]:
        calls.append(1)
        if len(calls) == 1:
            raise TransientError("blip")
        return AgentRunResult(status=RunStatus.SUCCEEDED), objective

    monkeypatch.setattr(agent_runner_module, "run_agent_objective", flaky)
    _, payload = _run(factory, DbRunStatus.PENDING)

    assert _deliver(payload)["status"] == "succeeded"
    assert len(calls) == 2


def test_a_delivery_while_the_first_still_runs_is_dropped(
    factory, dedup, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, payload = _run(factory, DbRunStatus.PENDING)
    second: dict[str, Any] = {}

    def loop(objective: Any) -> tuple[AgentRunResult, Any]:
        second.update(_deliver(payload))
        return AgentRunResult(status=RunStatus.SUCCEEDED), objective

    monkeypatch.setattr(agent_runner_module, "run_agent_objective", loop)

    assert _deliver(payload)["status"] == "succeeded"
    assert second["deduplicated"] is True


def test_a_redelivery_waits_out_the_lease_before_it_is_dropped(
    dedup, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[int] = []

    def retry(*, countdown: int) -> Retry:
        waits.append(countdown)
        return Retry()

    monkeypatch.setattr(run_agent_task, "retry", retry)
    dedup.seen(run_agent_task.dedup_key("k"), ttl_s=60)
    run_agent_task.push_request(called_directly=False, delivery_info={"redelivered": True})
    try:
        with pytest.raises(Retry):
            run_agent_task.is_duplicate("k")
        # Its next delivery is no redelivery: a claim still live by then has a live worker.
        run_agent_task.request.delivery_info = {"redelivered": False}
        assert run_agent_task.is_duplicate("k") is True
    finally:
        run_agent_task.pop_request()
    assert waits == [reliability._LEASE_S + 1]


def test_a_claim_is_renewed_while_its_task_runs_and_kept_for_the_ttl_after(
    factory, dedup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reliability, "_LEASE_S", 0.03)
    holds: list[float] = []
    hold = dedup.hold

    def spy(key: str, *, ttl_s: int) -> None:
        holds.append(ttl_s)
        hold(key, ttl_s=ttl_s)

    monkeypatch.setattr(dedup, "hold", spy)

    def loop(objective: Any) -> tuple[AgentRunResult, Any]:
        deadline = time.monotonic() + 10
        while len(holds) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        return AgentRunResult(status=RunStatus.SUCCEEDED), objective

    monkeypatch.setattr(agent_runner_module, "run_agent_objective", loop)
    _, payload = _run(factory, DbRunStatus.PENDING)
    _deliver(payload)

    assert len(holds) > 2 and set(holds[:-1]) == {0.03}
    assert holds[-1] == reliability._DEDUP_TTL_S
