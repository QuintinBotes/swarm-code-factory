"""A run in flight stops before its next model call once a hard cap is crossed (#230)."""

from __future__ import annotations

import uuid
from typing import Any

from scf_agent.testing import tool_response
from scf_agent.tools import ToolRegistry, ToolResult
from scf_contracts import AgentObjective, ModelRequest, ModelResponse, RunStatus, TokenUsage
from scf_obs.analytics.budgets import CapRefusal
from scf_worker.agent_runner import (
    SPEND_CAP_TTL_SECONDS,
    _run_cost_cap,
    build_agent_runner,
    spend_cap_guard,
)

WS = uuid.uuid4()
REASON = "spend_cap_reached: budget 'Team cap' (b-1) spent 10.00 of 10.00 USD"


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class Ledger:
    """Hard caps whose spend crosses the cap after ``crossed_after`` model calls."""

    def __init__(self, model: Model, crossed_after: int) -> None:
        self.model = model
        self.crossed_after = crossed_after
        self.reads = 0

    def hard_cap_refusal(self, **_: Any) -> CapRefusal | None:
        self.reads += 1
        if self.model.calls >= self.crossed_after:
            return CapRefusal(reason=REASON)
        return None


class Model:
    """Loops on a tool; each call takes ``seconds`` of the clock."""

    def __init__(self, clock: Clock, seconds: float) -> None:
        self.clock = clock
        self.seconds = seconds
        self.calls = 0

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        self.clock.now += self.seconds
        usage = TokenUsage(input_tokens=1, output_tokens=1)
        return tool_response("noop").model_copy(update={"usage": usage})

    def stream(self, request: ModelRequest):  # type: ignore[no-untyped-def]
        return iter(())


def _run(model: Model, ledger: Ledger, clock: Clock) -> Any:
    tools = ToolRegistry()
    tools.add("noop", lambda _: ToolResult(ok=True, output="y"))
    guard = spend_cap_guard(ledger, workspace_id=WS, project_id=None, clock=clock)  # type: ignore[arg-type]
    runner = build_agent_runner(
        model_client=model, tools=tools, token_budget=1_000_000, spend_cap=guard
    )
    return runner.run(AgentObjective(objective="loop"))


def test_a_crossed_cap_stops_the_run_after_at_most_one_more_call() -> None:
    clock = Clock()
    model = Model(clock, seconds=SPEND_CAP_TTL_SECONDS / 2)
    ledger = Ledger(model, crossed_after=3)

    result = _run(model, ledger, clock)

    assert result.status == RunStatus.FAILED
    assert "budget 'Team cap' (b-1)" in (result.error or "")
    assert model.calls - ledger.crossed_after <= 1


def test_the_caps_are_read_at_most_once_per_ttl() -> None:
    clock = Clock()
    model = Model(clock, seconds=0.0)
    ledger = Ledger(model, crossed_after=10**9)
    guard = spend_cap_guard(ledger, workspace_id=WS, project_id=None, clock=clock)  # type: ignore[arg-type]

    for _ in range(50):
        assert guard() is None
    assert ledger.reads == 1
    clock.now += SPEND_CAP_TTL_SECONDS
    guard()
    assert ledger.reads == 2


def test_a_spent_cap_stays_spent_without_another_read() -> None:
    clock = Clock()
    model = Model(clock, seconds=0.0)
    ledger = Ledger(model, crossed_after=0)
    guard = spend_cap_guard(ledger, workspace_id=WS, project_id=None, clock=clock)  # type: ignore[arg-type]

    assert guard() == REASON
    clock.now += 10 * SPEND_CAP_TTL_SECONDS
    assert guard() == REASON
    assert ledger.reads == 1


def test_a_run_takes_its_own_cost_cap_from_its_context() -> None:
    assert _run_cost_cap(AgentObjective(objective="x", context={"cost_cap_usd": "2.5"})) == 2.5
    assert _run_cost_cap(AgentObjective(objective="x")) is None


class _Unreadable:
    def list(self, **_: Any) -> list[Any]:
        raise ConnectionError("budget store down")


def test_an_unreadable_budget_store_never_fails_a_running_run() -> None:
    from scf_api.services.observability_analytics_service import ObservabilityAnalyticsService

    caps = ObservabilityAnalyticsService.__new__(ObservabilityAnalyticsService)
    caps._budgets = _Unreadable()  # type: ignore[assignment]
    guard = spend_cap_guard(caps, workspace_id=WS, project_id=None)
    assert guard() is None


def test_a_runs_checks_record_their_calls_and_stop_at_a_spent_cap(monkeypatch: Any) -> None:
    # #899: the reviewer, red team, verifier and drafter called models unrecorded and uncapped.
    from types import SimpleNamespace

    import scf_api.services.observability_analytics_service as analytics
    from scf_worker import review
    from scf_worker.review import ReviewerRefused, metered_check_client

    recorded: list[Any] = []
    refusal: list[CapRefusal] = []
    monkeypatch.setattr(
        analytics,
        "build_analytics_service",
        lambda factory: SimpleNamespace(
            hard_cap_refusal=lambda **_: refusal[0] if refusal else None
        ),
    )
    monkeypatch.setattr(
        review, "build_usage_meter", lambda factory: SimpleNamespace(record=recorded.append)
    )
    task = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4())
    workflow_run_id = uuid.uuid4()
    make = metered_check_client(
        lambda model: Model(Clock(), seconds=0),
        None,  # type: ignore[arg-type]
        workspace_id=WS,
        workflow_run_id=workflow_run_id,
        task=task,  # type: ignore[arg-type]
        repository="example/app",
    )

    make("gpt-4o").complete(ModelRequest(model="gpt-4o"))
    [usage] = recorded
    assert (usage.workflow_run_id, usage.task_id, usage.agent_run_id) == (
        workflow_run_id,
        task.id,
        None,
    )
    assert (usage.prompt_tokens, usage.completion_tokens) == (1, 1)

    refusal.append(CapRefusal(reason=REASON))
    try:
        make("gpt-4o")
    except ReviewerRefused as refused:
        assert refused.reason == REASON
    else:
        raise AssertionError("a spent cap must refuse the check's model")
