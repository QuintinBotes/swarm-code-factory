"""Run token budgets stop the run before the next model call (ADR-0008)."""

from __future__ import annotations

import pytest

from scf_agent import AgentRunner
from scf_agent.budget import BudgetedModelClient
from scf_agent.providers.base import ModelClientError
from scf_agent.testing import ScriptedModelClient, tool_response
from scf_agent.tools import ToolRegistry, ToolResult
from scf_contracts import AgentObjective, ModelRequest, ModelResponse, RunStatus, TokenUsage


class Metered:
    """Reports 60 tokens per call."""

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        return ModelResponse(content="ok", usage=TokenUsage(input_tokens=50, output_tokens=10))

    def stream(self, request: ModelRequest):  # type: ignore[no-untyped-def]
        return iter(())


def test_budget_is_checked_before_each_call() -> None:
    inner = Metered()
    client = BudgetedModelClient(inner, max_tokens=100)
    request = ModelRequest(model="m")
    assert client.complete(request).stop_reason is None
    assert client.complete(request).stop_reason is None
    stopped = client.complete(request)
    assert stopped.stop_reason == "budget_exhausted"
    assert inner.calls == 2, "an exhausted budget never reaches the provider"
    assert client.used_tokens == 120 and not client.estimated


def test_unmetered_providers_are_charged_an_estimate() -> None:
    unmetered = ScriptedModelClient(responses=[ModelResponse(content="x" * 400)])
    client = BudgetedModelClient(unmetered, max_tokens=50)
    client.complete(ModelRequest(model="m"))
    assert client.estimated and client.used_tokens == 100
    assert client.exhausted


def test_exhausted_stream_raises() -> None:
    client = BudgetedModelClient(Metered(), max_tokens=1)
    client.complete(ModelRequest(model="m"))
    with pytest.raises(ModelClientError, match="budget"):
        client.stream(ModelRequest(model="m"))


def test_nonpositive_budget_is_rejected() -> None:
    with pytest.raises(ValueError):
        BudgetedModelClient(Metered(), max_tokens=0)


def test_a_looping_run_fails_at_its_budget() -> None:
    tools = ToolRegistry()
    tools.add("noop", lambda _: ToolResult(ok=True, output="y" * 2000))
    looping = ScriptedModelClient(responses=[], default=tool_response("noop"))
    runner = AgentRunner(BudgetedModelClient(looping, max_tokens=1_000), tools=tools)
    result = runner.run(AgentObjective(objective="loop forever"))
    assert result.status == RunStatus.FAILED
    assert "budget_exhausted" in (result.error or "")


class LoopingPriced:
    """Asks for a tool every call; each call is 250k input tokens of ``model``.

    On ``claude-opus-5-5`` ($4 per million input tokens) a call costs $1.
    """

    def __init__(self, model: str = "claude-opus-5-5") -> None:
        self.calls = 0
        self.model = model

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        return tool_response("noop").model_copy(
            update={"model": self.model, "usage": TokenUsage(input_tokens=250_000, output_tokens=0)}
        )

    def stream(self, request: ModelRequest):  # type: ignore[no-untyped-def]
        return iter(())


def _loop(client: BudgetedModelClient) -> AgentRunner:
    tools = ToolRegistry()
    tools.add("noop", lambda _: ToolResult(ok=True, output="y"))
    return AgentRunner(client, tools=tools)


class Crossing:
    """A hard cap read that reports the cap crossed after ``after`` checks."""

    def __init__(self, after: int) -> None:
        self.after = after
        self.checks = 0

    def __call__(self) -> str | None:
        self.checks += 1
        if self.checks > self.after:
            return "spend_cap_reached: budget 'Team' (b-1) spent 101.00 of 100.00 USD"
        return None


def test_a_run_stops_at_its_own_cost_cap_with_a_distinct_reason() -> None:
    inner = LoopingPriced()
    client = BudgetedModelClient(inner, max_tokens=10_000_000, max_cost_usd=2.5)
    result = _loop(client).run(AgentObjective(objective="loop forever"))
    assert result.status == RunStatus.FAILED
    assert "run_cost_cap_reached" in (result.error or "")
    assert "token budget" not in (result.error or "")
    assert inner.calls == 3, "$1 a call: the call that crosses $2.50 is the last one"


def test_a_crossed_hard_cap_stops_the_run_before_its_next_call() -> None:
    inner = LoopingPriced()
    client = BudgetedModelClient(inner, max_tokens=10_000_000, spend_cap=Crossing(after=2))
    result = _loop(client).run(AgentObjective(objective="loop forever"))
    assert result.status == RunStatus.FAILED
    assert "budget 'Team' (b-1)" in (result.error or "")
    assert inner.calls == 2, "no model call is made once the cap reads as crossed"


def test_unpriced_usage_never_counts_toward_a_cost_cap() -> None:
    inner = LoopingPriced(model="local-cli:claude")
    client = BudgetedModelClient(inner, max_tokens=750_000, max_cost_usd=0.01)
    result = _loop(client).run(AgentObjective(objective="loop forever"))
    assert client.spent_usd == 0.0 and client.priced_calls == 0
    assert inner.calls == 3, "the token budget bounds an unpriced run"
    assert result.status == RunStatus.FAILED
    assert "token budget of 750000 exhausted" in (result.error or "")
    assert "could not be applied" in (result.error or "")


def test_a_token_stop_without_a_currency_cap_says_nothing_of_one() -> None:
    client = BudgetedModelClient(LoopingPriced(model="local-cli:claude"), max_tokens=1)
    client.complete(ModelRequest(model="m"))
    assert client.stop_reason() == "run token budget of 1 exhausted"


def test_a_crossed_cap_also_refuses_a_stream() -> None:
    client = BudgetedModelClient(LoopingPriced(), max_tokens=10, spend_cap=Crossing(after=0))
    with pytest.raises(ModelClientError, match="spend_cap_reached"):
        client.stream(ModelRequest(model="m"))
