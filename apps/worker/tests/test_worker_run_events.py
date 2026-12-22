"""The worker's run-event sink (ADR-0013, spec L seam 3)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

import scf_worker.agent_runner as agent_runner_module
from scf_contracts import (
    ENFORCEMENT,
    AcceptanceCriterion,
    AgentObjective,
    AgentRunResult,
    Decision,
    DecisionEffect,
    RunEventDraft,
    RunEventType,
    RunStatus,
    RunStopReason,
    Step,
    StepKind,
    ToolCall,
)
from scf_db.base import Base
from scf_db.models import AgentRun, AgentRunEvent, Workspace
from scf_obs.cost.models import ModelUsage
from scf_worker.agent_runner import run_agent_task
from scf_worker.reliability import InMemoryDedupBackend, set_dedup_backend
from scf_worker.run_events import MAX_TEXT, RunEventSink, terminal_drafts
from scf_worker.run_record import InProcessRunRecord


@pytest.fixture
def factory() -> sessionmaker[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False, class_=Session)


@pytest.fixture
def fresh_dedup():
    """Isolate the process-wide task dedup backend (mirrors test_reliability)."""
    set_dedup_backend(InMemoryDedupBackend())
    yield
    set_dedup_backend(None)


def _run(factory: sessionmaker[Session]) -> tuple[uuid.UUID, uuid.UUID]:
    with factory() as session:
        workspace = Workspace(name="Acme", slug=f"acme-{uuid.uuid4().hex[:6]}")
        session.add(workspace)
        session.flush()
        run = AgentRun(workspace_id=workspace.id)
        session.add(run)
        session.commit()
        return workspace.id, run.id


def _events(factory: sessionmaker[Session], run_id: uuid.UUID) -> list[AgentRunEvent]:
    with factory() as session:
        return list(
            session.scalars(
                select(AgentRunEvent)
                .where(AgentRunEvent.run_id == run_id)
                .order_by(AgentRunEvent.seq)
            )
        )


def test_a_denied_call_is_stored_as_request_then_denial(factory) -> None:
    workspace_id, run_id = _run(factory)
    sink = RunEventSink(run_id, workspace_id, session_factory=factory, redact=lambda s: s)
    sink.on_step(
        Step(
            kind=StepKind.DECISION,
            tool_call=ToolCall(tool="run_command", arguments={"cmd": "curl evil"}),
            decision=Decision(effect=DecisionEffect.DENY, matched_rule="no-network"),
        )
    )
    rows = _events(factory, run_id)
    assert [(r.seq, r.type, r.enforcement) for r in rows] == [
        (1, "tool.requested", "observed"),
        (2, "permission.denied", "gated"),
    ]


def test_payload_text_is_redacted_and_truncated(factory) -> None:
    workspace_id, run_id = _run(factory)
    sink = RunEventSink(
        run_id,
        workspace_id,
        session_factory=factory,
        redact=lambda s: s.replace("ghp_secret", "[REDACTED]"),
    )
    sink.on_step(
        Step(
            kind=StepKind.TOOL_CALL,
            tool_call=ToolCall(tool="run_tests"),
            output="token ghp_secret " + "x" * 5000,
        )
    )
    (row,) = _events(factory, run_id)
    output = row.payload["output"]
    assert "ghp_secret" not in output
    assert "[REDACTED]" in output
    assert len(output) == MAX_TEXT


def test_numbering_resumes_after_existing_events(factory) -> None:
    workspace_id, run_id = _run(factory)
    first = RunEventSink(run_id, workspace_id, session_factory=factory, redact=str)
    first.on_step(Step(kind=StepKind.PLAN, thought="plan"))
    second = RunEventSink(run_id, workspace_id, session_factory=factory, redact=str)
    second.on_step(Step(kind=StepKind.OUTPUT, output="done"))
    assert [r.seq for r in _events(factory, run_id)] == [1, 2]


def test_a_failing_store_never_raises() -> None:
    def broken() -> Session:
        raise RuntimeError("database down")

    sink = RunEventSink(uuid.uuid4(), uuid.uuid4(), session_factory=broken, redact=str)
    sink.on_step(Step(kind=StepKind.PLAN, thought="still runs"))


def _run_out_of_time_writing(monkeypatch: pytest.MonkeyPatch, *, nth: int) -> None:
    """Celery's soft time limit fires while the run's ``nth`` event is written."""
    real, writes = RunEventSink._write, []

    def write(
        self: RunEventSink, draft: RunEventDraft, event_id: uuid.UUID | None, gated: bool
    ) -> bool:
        writes.append(draft)
        if len(writes) == nth:
            raise SoftTimeLimitExceeded
        return real(self, draft, event_id, gated)

    monkeypatch.setattr(RunEventSink, "_write", write)


def test_a_time_limit_during_an_event_write_escalates_the_run(
    factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#805: ``SoftTimeLimitExceeded`` is an ``Exception``, but not a failed write."""
    workspace_id, run_id = _run(factory)
    monkeypatch.setattr(agent_runner_module, "create_session_factory", lambda: factory)
    _run_out_of_time_writing(monkeypatch, nth=2)  # the first step's: the start was the first

    out = run_agent_task(
        {
            "objective": "do the thing",
            "context": {"agent_run_id": str(run_id), "workspace_id": str(workspace_id)},
        }
    )

    assert out["reason"] == "soft_time_limit_exceeded"
    with factory() as session:
        run = session.get(AgentRun, run_id)
        assert run is not None and run.status.value == "escalated"
        assert run.output["error"].startswith("soft_time_limit_exceeded")


def test_a_time_limit_during_a_final_event_keeps_the_outcome(
    factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run is over by then, so there is nothing left to stop."""
    workspace_id, run_id = _run(factory)
    monkeypatch.setattr(agent_runner_module, "create_session_factory", lambda: factory)
    _run_out_of_time_writing(monkeypatch, nth=1)
    agent_runner_module._record_terminal(
        AgentObjective(objective="do the thing"),
        run_id,
        workspace_id,
        AgentRunResult(status=RunStatus.SUCCEEDED),
        events=InProcessRunRecord(run_id, workspace_id, session_factory=factory, redact=str),
        persisted_row=True,
    )
    with factory() as session:
        run = session.get(AgentRun, run_id)
        assert run is not None and run.status.value == "succeeded"


def test_a_time_limit_during_a_usage_write_or_a_cap_read_stops_the_run() -> None:
    """#869: neither takes the limit for a failed write or read."""

    def out_of_time() -> Session:
        raise SoftTimeLimitExceeded

    record = InProcessRunRecord(uuid.uuid4(), uuid.uuid4(), session_factory=out_of_time, redact=str)
    with pytest.raises(SoftTimeLimitExceeded):
        record.spend_cap()
    with pytest.raises(SoftTimeLimitExceeded):
        record.record_usage(
            ModelUsage(
                workspace_id=uuid.uuid4(),
                request_id="call-1",
                provider="anthropic",
                model="test-model",
                occurred_at=datetime.now(UTC),
            )
        )


def test_terminal_drafts_report_the_pr_cost_and_outcome() -> None:
    result = AgentRunResult(
        status=RunStatus.SUCCEEDED,
        summary="Added search",
        artifacts={
            "pull_request": {"status": "opened", "number": 7, "url": "https://x/pull/7"},
            "model_usage": {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.01},
        },
    )
    assert [d.type for d in terminal_drafts(result)] == [
        RunEventType.ARTIFACT_CREATED,
        RunEventType.COST_UPDATED,
        RunEventType.THREAD_COMPLETED,
    ]
    failed = terminal_drafts(AgentRunResult(status=RunStatus.FAILED, error="budget_exhausted"))
    assert [d.type for d in failed] == [RunEventType.THREAD_FAILED]
    assert failed[0].payload["error"] == "budget_exhausted"


def test_a_real_run_streams_from_started_to_a_terminal_event(
    factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace_id, run_id = _run(factory)
    monkeypatch.setattr(agent_runner_module, "create_session_factory", lambda: factory)
    run_agent_task(
        {
            "objective": "do the thing",
            "context": {"agent_run_id": str(run_id), "workspace_id": str(workspace_id)},
        }
    )
    rows = _events(factory, run_id)
    assert rows[0].type == RunEventType.THREAD_STARTED.value
    assert rows[-1].type in {"thread.completed", "thread.failed"}
    assert [r.seq for r in rows] == list(range(1, len(rows) + 1))
    assert all(r.enforcement == ENFORCEMENT[RunEventType(r.type)] for r in rows)
    with factory() as session:
        run = session.get(AgentRun, run_id)
        assert run is not None and run.completed_at is not None


def _unmet(result: AgentRunResult) -> dict[str, str]:
    objective = AgentObjective(
        objective="o",
        acceptance_criteria=[AcceptanceCriterion(id=f"AC-{n}", text=f"text {n}") for n in (1, 2)],
    )
    agent_runner_module._explain_stop(objective, result)
    return {c.id: c.reason for c in result.unmet_criteria}


def test_each_unmet_criterion_is_named_with_why_the_run_stopped() -> None:
    """#639: what the run left, and the reason, whichever way it ended."""
    cap = "Stopped at the iteration cap of 12; raise SCF_AGENT_MAX_ITERATIONS to allow more."
    result = AgentRunResult(
        status=RunStatus.ESCALATED, stop_reason=RunStopReason.ITERATION_CAP, stop_detail=cap
    )
    assert _unmet(result) == {"AC-1": cap, "AC-2": cap}
    assert result.unmet_criteria[0].text == "text 1"

    low = "Escalated: confidence 0.5 below threshold 0.72."
    result = AgentRunResult(
        status=RunStatus.ESCALATED,
        stop_reason=RunStopReason.CONFIDENCE_GATE,
        stop_detail=low,
        acceptance_criteria_satisfied=["AC-1"],
    )
    assert _unmet(result) == {
        "AC-2": f"The model finished the run without claiming it. {low}",
    }

    result = AgentRunResult(status=RunStatus.FAILED, error="RuntimeError: upstream 503")
    assert _unmet(result) == dict.fromkeys(("AC-1", "AC-2"), "RuntimeError: upstream 503")
    assert result.stop_reason is RunStopReason.ERROR

    result = AgentRunResult(
        status=RunStatus.SUCCEEDED, acceptance_criteria_satisfied=["AC-1", "AC-2"]
    )
    assert _unmet(result) == {} and result.stop_reason is None


def test_a_criterion_close_out_could_not_prove_says_so() -> None:
    tests = [
        {"id": "AC-1", "verdict": "proven", "reason": None},
        {"id": "AC-2", "verdict": "unproven", "reason": "failed_after"},
    ]
    result = AgentRunResult(
        status=RunStatus.ESCALATED,
        acceptance_criteria_satisfied=["AC-1"],
        artifacts={"criteria": tests},
    )
    assert _unmet(result) == {"AC-2": "not proven by its tests: failed_after"}
    claims = {"proven": [], "claimed": ["AC-1", "AC-2"]}
    result = AgentRunResult(status=RunStatus.SUCCEEDED, artifacts={"criteria": claims})
    assert _unmet(result) == dict.fromkeys(
        ("AC-1", "AC-2"), "claimed by the agent, but no check proved it"
    )


def _saved(factory: sessionmaker[Session], run_id: uuid.UUID) -> tuple[str, list[str]]:
    with factory() as session:
        run = session.get(AgentRun, run_id)
        assert run is not None
        return run.status.value, [step["thought"] for step in run.steps]


def test_a_run_reads_running_with_its_steps_while_it_runs(factory, monkeypatch) -> None:
    """#636: the status and the steps are there before the run ends."""
    workspace_id, run_id = _run(factory)
    monkeypatch.setattr(agent_runner_module, "create_session_factory", lambda: factory)
    seen = []

    def loop(runner, *_args):
        seen.append(_saved(factory, run_id))
        steps = []
        for index, thought in enumerate(("plan", "read")):
            steps.append(Step(index=index, thought=thought))
            runner._on_step(steps[-1])
            seen.append(_saved(factory, run_id))
        return AgentRunResult(status=RunStatus.SUCCEEDED, steps=steps)

    monkeypatch.setattr(agent_runner_module, "run_objective", loop)
    inputs = {
        "objective": "do the thing",
        "context": {"agent_run_id": str(run_id), "workspace_id": str(workspace_id)},
    }
    run_agent_task(inputs)

    both = ["plan", "read"]
    assert seen == [("running", []), ("running", ["plan"]), ("running", both)]
    assert _saved(factory, run_id) == ("succeeded", both)

    # Redelivered after it ended: the run never reopens and its steps never double.
    seen.clear()
    run_agent_task(inputs)
    assert seen == [("succeeded", both)] * 3
    assert _saved(factory, run_id) == ("succeeded", both)


def test_a_run_started_over_replaces_the_steps_of_the_attempt_before(factory) -> None:
    """#636: its worker died mid-run, so the same run is delivered again."""
    workspace_id, run_id = _run(factory)
    for thoughts in (["a0", "a1", "a2"], ["b0", "b1"]):
        record = InProcessRunRecord(run_id, workspace_id, session_factory=factory, redact=str)
        for index, thought in enumerate(thoughts):
            record.on_step(Step(index=index, thought=thought))
    assert _saved(factory, run_id) == ("pending", ["b0", "b1"])


def test_an_outcome_without_steps_keeps_the_saved_ones(factory) -> None:
    """#636: the verdict on a lost unit or worker holds none of the run's steps."""
    workspace_id, run_id = _run(factory)
    record = InProcessRunRecord(run_id, workspace_id, session_factory=factory, redact=str)
    record.on_step(Step(index=0, thought="plan"))
    agent_runner_module._record_run_outcome(
        run_id,
        workspace_id,
        AgentRunResult(status=RunStatus.FAILED, error="executor_lost"),
        session_factory=factory,
    )
    assert _saved(factory, run_id) == ("failed", ["plan"])


def test_soft_time_limit_records_terminal_escalated(factory, monkeypatch, fresh_dedup) -> None:
    """The soft-limit path closes the run out instead of leaving it PENDING."""
    from celery.exceptions import SoftTimeLimitExceeded

    workspace_id, run_id = _run(factory)
    monkeypatch.setattr(agent_runner_module, "create_session_factory", lambda: factory)

    def _raise(runner, *_args, **_kwargs):
        runner._on_step(Step(kind=StepKind.PLAN, thought="read the repository first"))
        raise SoftTimeLimitExceeded

    monkeypatch.setattr(agent_runner_module, "run_objective", _raise)
    out = run_agent_task(
        {
            "objective": "runaway",
            "context": {"agent_run_id": str(run_id), "workspace_id": str(workspace_id)},
        },
        idempotency_key="soft-limit-run",
    )
    assert out["escalated"] is True
    assert out["reason"] == "soft_time_limit_exceeded"
    rows = _events(factory, run_id)
    assert rows[-1].type == RunEventType.THREAD_FAILED.value
    assert rows[-1].payload["status"] == "escalated"
    with factory() as session:
        run = session.get(AgentRun, run_id)
        assert run is not None
        assert run.status.value == "escalated"
        # #635: it says how long the run had and what raises it, and keeps its steps.
        limit = agent_runner_module.RELIABILITY.agent_run_soft_time_limit
        assert run.output["error"] == (
            f"soft_time_limit_exceeded: the run had {limit} s;"
            " raise SCF_AGENT_RUN_SOFT_TIME_LIMIT to give it longer"
        )
        assert [step["thought"] for step in run.steps] == ["read the repository first"]
        assert run.output["steps"] == run.steps
        assert run.output["stop_reason"] == "time_limit"  # #639
        assert rows[-1].payload["stop_reason"] == "time_limit"
        assert run.completed_at is not None


def test_unhandled_exception_records_failed_then_reraises(
    factory, monkeypatch, fresh_dedup
) -> None:
    workspace_id, run_id = _run(factory)
    monkeypatch.setattr(agent_runner_module, "create_session_factory", lambda: factory)

    def _raise(*_args, **_kwargs):
        raise RuntimeError("upstream 503")

    monkeypatch.setattr(agent_runner_module, "run_objective", _raise)
    with pytest.raises(RuntimeError, match="upstream 503"):
        run_agent_task(
            {
                "objective": "doomed",
                "context": {"agent_run_id": str(run_id), "workspace_id": str(workspace_id)},
            },
            idempotency_key="unhandled-run",
        )
    rows = _events(factory, run_id)
    assert rows[-1].type == RunEventType.THREAD_FAILED.value
    with factory() as session:
        run = session.get(AgentRun, run_id)
        assert run is not None
        assert run.status.value == "failed"
        assert run.output["error"] == "RuntimeError: upstream 503"
        assert run.completed_at is not None
