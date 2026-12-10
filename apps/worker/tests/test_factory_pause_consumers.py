"""A paused factory starts nothing and integrates nothing, then goes on (#610).

Hermetic: the fixtures of the dispatch-queue and native-queue tests.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
import test_native_integration_queue as _native
import test_pm_dispatch as _base
import test_pm_dispatch_queue as _queue
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services.automation_actions import standing_authorisation
from scf_api.services.pm_service import PMConnectionService
from scf_contracts import AgentObjective
from scf_db.base import Base
from scf_db.models import (
    FactoryPause,
    FactoryStop,
    RepositoryConnection,
    Task,
    WorkflowRun,
    Workspace,
)
from scf_db.models.enums import ApprovalStatus
from scf_worker.tasks.pm_dispatch import resume_dispatch_queue
from scf_worker.temporal_services import factory_gate_service
from scf_workflow.temporal.payloads import FactoryGateInput

globals().update(
    {
        name: getattr(_queue, name)
        for name in ("factory", "project_id", "connections", "tracker", "enqueued")
    }
)

NOW = datetime(2026, 12, 10, tzinfo=UTC)
FakeTracker = _queue.FakeTracker


@pytest.fixture(autouse=True)
def _no_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCF_AUTONOMY_DISABLED", raising=False)


@pytest.fixture
def queues() -> Iterator[sessionmaker[Session]]:
    """A schema of its own for the integration-queue tests (their workspace differs)."""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sessions() as s:
        s.add(Workspace(id=_native.WS, name="Acme", slug="acme"))
        s.commit()
    yield sessions
    engine.dispose()


@pytest.fixture
def host() -> _native.FakeHost:
    fake = _native.FakeHost()
    fake.open(7)
    return fake


def _pause(factory: sessionmaker[Session], workspace_id: uuid.UUID | None, **values: Any) -> None:
    common: dict[str, Any] = {"reason": "incident", "paused_by": "user:a", "paused_at": NOW}
    common = {"cancel_in_flight": False, **common, **values}
    with factory() as s:
        if workspace_id is None:
            s.add(FactoryStop(**common))
        else:
            s.add(FactoryPause(workspace_id=workspace_id, **common))
        s.commit()


def _resume(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        for model in (FactoryPause, FactoryStop):
            for row in s.scalars(select(model)):
                row.resumed_at, row.resumed_by = NOW, "user:a"
        s.commit()


def _repository(factory: sessionmaker[Session], name: str) -> uuid.UUID:
    with factory() as s:
        return s.scalars(
            select(RepositoryConnection.id).where(RepositoryConnection.name == name)
        ).one()


# --------------------------------------------------------------------------- #
# Labelled issues                                                              #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("scope", ["workspace", "repository", "everywhere"])
def test_a_labelled_issue_is_queued_while_paused_and_starts_after(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    tracker: FakeTracker,
    enqueued: list[AgentObjective],
    scope: str,
) -> None:
    connection_id = _queue._connection(factory, project_id, max_active_runs=2)
    tracker.add("1")
    if scope == "repository":
        repository = _repository(factory, "acme/widgets")
        _pause(factory, _base.WS_ID, repository_connection_id=repository)
    else:
        _pause(factory, None if scope == "everywhere" else _base.WS_ID)

    result = _queue._label(factory, connections, connection_id, "1")

    assert (result["dispatch_action"], result["dispatch_reason"]) == ("queued", "factory_paused")
    assert resume_dispatch_queue(factory, _base.WS_ID, connections=connections) == 0
    assert enqueued == []

    _resume(factory)
    assert resume_dispatch_queue(factory, _base.WS_ID, connections=connections) == 1
    assert [_queue._issue_of(o) for o in enqueued] == ["1"]
    assert _queue._queue(connections, connection_id) == []


def test_a_pause_of_another_repository_holds_nothing_here(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    tracker: FakeTracker,
    enqueued: list[AgentObjective],
) -> None:
    connection_id = _queue._connection(factory, project_id, max_active_runs=2)
    tracker.add("1")
    _pause(factory, _base.WS_ID, repository_connection_id=_repository(factory, "acme/web"))

    _queue._label(factory, connections, connection_id, "1")

    assert len(enqueued) == 1


# --------------------------------------------------------------------------- #
# Integration queues                                                           #
# --------------------------------------------------------------------------- #


def test_a_paused_entry_leaves_the_hosts_queue_and_is_handed_in_again_after(
    queues: sessionmaker[Session], host: _native.FakeHost
) -> None:
    _native._native(queues).enqueue(_native._change(queues))
    assert _native._step(queues, host) == "wait"
    _pause(queues, _native.WS)

    assert _native._step(queues, host) == "wait"
    assert _native._step(queues, host) == "wait"  # taken out once

    assert host.dequeued == [7]
    assert _native._entry(queues).state == "queued"
    [audit] = _native._audits(queues, "auto_integration.dequeued")
    assert audit.details["reason"] == "factory_paused"

    _resume(queues)
    _native._step(queues, host)
    assert host.enqueued == [(7, _native.HEAD)] * 2
    host.integrate(7)
    _native._step(queues, host)
    assert _native._entry(queues).state == "integrated"


def test_cancelling_in_flight_work_empties_the_queue(
    queues: sessionmaker[Session], host: _native.FakeHost
) -> None:
    _native._native(queues).enqueue(_native._change(queues))
    _native._step(queues, host)
    _pause(queues, None, cancel_in_flight=True)

    assert _native._step(queues, host) == "next"

    assert host.dequeued == [7]
    entry = _native._entry(queues)
    assert (entry.state, entry.reason) == ("left", "factory_paused")


def test_an_entry_the_host_integrated_before_the_pause_is_done(
    queues: sessionmaker[Session], host: _native.FakeHost
) -> None:
    _native._native(queues).enqueue(_native._change(queues))
    _native._step(queues, host)
    host.integrate(7)
    _pause(queues, _native.WS)

    assert _native._step(queues, host) == "next"

    assert _native._entry(queues).state == "integrated" and host.dequeued == []


def test_the_environment_override_takes_out_what_no_person_approved(
    queues: sessionmaker[Session], host: _native.FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    _native._native(queues).enqueue(_native._change(queues))
    _native._step(queues, host)
    monkeypatch.setenv("SCF_AUTONOMY_DISABLED", "1")

    assert _native._step(queues, host) == "next"

    entry = _native._entry(queues)
    assert (entry.state, entry.reason) == ("left", "autonomy_disabled")
    assert host.dequeued == [7]


def test_the_environment_override_outranks_a_standing_authorisation(
    queues: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _native._opt_in(queues, ApprovalStatus.APPROVED)
    with queues() as s:
        assert standing_authorisation(s, _native.WS, _native.REPO) is not None
        monkeypatch.setenv("SCF_AUTONOMY_DISABLED", "1")
        assert standing_authorisation(s, _native.WS, _native.REPO) is None


# --------------------------------------------------------------------------- #
# Runs in flight                                                               #
# --------------------------------------------------------------------------- #


def test_the_gate_holds_a_run_whose_repository_is_paused(
    factory: sessionmaker[Session], project_id: uuid.UUID
) -> None:
    with factory() as s:
        connection = RepositoryConnection(
            workspace_id=_base.WS_ID, repo_id="acme/app", name="acme/app"
        )
        task = Task(
            workspace_id=_base.WS_ID,
            project_id=project_id,
            key="CORE-1",
            title="t",
            repo_targets=[{"repo": "acme/app"}],
        )
        s.add_all([connection, task])
        s.flush()
        run = WorkflowRun(workspace_id=_base.WS_ID, task_id=task.id)
        s.add(run)
        s.commit()
        gate = FactoryGateInput(workflow_run_id=run.id, workspace_id=_base.WS_ID)
    paused = factory_gate_service(factory)

    assert paused(gate) is False
    repository = _repository(factory, "acme/app")
    _pause(factory, _base.WS_ID, repository_connection_id=repository)
    assert paused(gate) is True
    _resume(factory)
    assert paused(gate) is False
