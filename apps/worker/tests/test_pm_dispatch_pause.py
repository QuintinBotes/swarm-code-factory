"""Issue dispatch pauses when the model account is spent (#393 criteria 2, 3 and 5).

A run that ends on ``ModelCreditExhausted`` fails with ``model_credit_exhausted``,
tells its issue it did not start work, and pauses dispatch for the workspace:
later labelled issues are queued with ``dispatch_paused`` and nothing starts,
while runs already in flight carry on. Resuming starts the queue up to the cap.

Hermetic: the fixtures of ``test_pm_dispatch`` and ``test_pm_dispatch_queue``.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import test_pm_dispatch as _base
import test_pm_dispatch_queue as _queue_tests
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_agent.providers import ModelCreditExhausted
from scf_api.services.pm_service import PMConnectionService
from scf_contracts import AgentObjective, AgentRunResult, RunStatus
from scf_db.models import AgentRun
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_db.models.pm import PMDispatchPause
from scf_worker.agent_runner import _maybe_tracker_writeback, failure_result
from scf_worker.tasks.pm_dispatch import resume_dispatch_queue

globals().update(
    {
        name: getattr(_queue_tests, name)
        for name in ("factory", "project_id", "connections", "tracker", "enqueued")
    }
)

WS_ID = _base.WS_ID
FakeTracker = _queue_tests.FakeTracker


def _end_out_of_credit(
    factory: sessionmaker[Session], connections: PMConnectionService, run_id: str
) -> AgentRunResult:
    """A dispatched run fails on its first model call: the worker's terminal path."""
    result = failure_result(uuid.UUID(run_id), None, ModelCreditExhausted("402 billing"))
    with factory() as session:
        run = session.get(AgentRun, uuid.UUID(run_id))
        assert run is not None
        run.status = DbRunStatus.FAILED
        context = run.inputs["context"]
        session.commit()
    _maybe_tracker_writeback(
        AgentObjective(objective="x", context=context),
        uuid.UUID(run_id),
        WS_ID,
        result,
        session_factory=factory,
        connections=connections,
    )
    return result


def test_a_spent_account_fails_the_run_with_its_reason() -> None:
    result = failure_result(uuid.uuid4(), None, ModelCreditExhausted("402 billing"))
    assert (result.status, result.error) == (RunStatus.FAILED, "model_credit_exhausted")
    # Any other provider failure keeps its own name.
    other = failure_result(uuid.uuid4(), None, RuntimeError("boom"))
    assert other.error == "RuntimeError: boom"


def test_out_of_credit_pauses_dispatch_queues_new_issues_and_spares_runs_in_flight(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    tracker: FakeTracker,
    enqueued: list[AgentObjective],
    monkeypatch,
) -> None:
    comments: list[tuple[str, str]] = []

    async def comment(external_id: str, body: str) -> str:
        comments.append((external_id, body))
        return "1"

    monkeypatch.setattr(tracker, "comment_external", comment, raising=False)
    connection_id = _queue_tests._connection(factory, project_id, max_active_runs=2)
    for number in ("1", "2", "3", "4"):
        tracker.add(number)
    run_1 = _queue_tests._label(factory, connections, connection_id, "1")["run_id"]
    run_2 = _queue_tests._label(factory, connections, connection_id, "2")["run_id"]
    assert _queue_tests._label(factory, connections, connection_id, "3")["dispatch_action"] == (
        "queued"
    )

    _end_out_of_credit(factory, connections, run_1)

    # Criterion 2: the issue hears the run did not start work, and why.
    [(issue, body)] = comments
    assert issue == "1"
    assert "did not start work" in body and "model_credit_exhausted" in body
    assert "finished with state" not in body
    # Criterion 3: the pause names what set it, when, and the run.
    with factory() as session:
        [pause] = session.scalars(select(PMDispatchPause)).all()
    assert (pause.workspace_id, pause.reason, pause.run_id) == (
        WS_ID,
        "model_credit_exhausted",
        uuid.UUID(run_1),
    )
    assert pause.paused_by == "model_provider" and pause.paused_at is not None
    # The freed slot starts nothing; a new label is queued, not run.
    assert [_queue_tests._issue_of(o) for o in enqueued] == ["1", "2"]
    fourth = _queue_tests._label(
        factory, connections, connection_id, "4", at=_queue_tests.T0 + timedelta(minutes=1)
    )
    assert (fourth["dispatch_action"], fourth["dispatch_reason"]) == ("queued", "dispatch_paused")
    assert len(enqueued) == 2
    assert _queue_tests._queue(connections, connection_id) == [
        ("3", "dispatch_paused"),
        ("4", "dispatch_paused"),
    ]
    # Criterion 5: the run already in flight is not cancelled.
    with factory() as session:
        in_flight = session.get(AgentRun, uuid.UUID(run_2))
        assert in_flight is not None and in_flight.status == DbRunStatus.PENDING

    # A second spent run finds the pause already set.
    with factory() as session:
        session.get(AgentRun, uuid.UUID(run_2)).status = DbRunStatus.RUNNING  # type: ignore[union-attr]
        session.commit()
    _end_out_of_credit(factory, connections, run_2)
    with factory() as session:
        assert session.scalars(select(PMDispatchPause.run_id)).all() == [uuid.UUID(run_1)]

    # Criterion 4 (worker half): once resumed, queued issues start up to the cap.
    with factory() as session:
        session.delete(session.scalars(select(PMDispatchPause)).one())
        session.commit()
    assert resume_dispatch_queue(factory, WS_ID, connections=connections) == 2
    assert [_queue_tests._issue_of(o) for o in enqueued] == ["1", "2", "3", "4"]
    assert _queue_tests._queue(connections, connection_id) == []
