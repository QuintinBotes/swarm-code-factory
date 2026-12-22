"""Run token budgets stop the run before the next model call (ADR-0008)."""

from __future__ import annotations

import pytest

from scf_agent import AgentRunner
from scf_agent.budget import DEFAULT_RUN_TOKEN_BUDGET, BudgetedModelClient
from scf_agent.providers.base import ModelClientError
from scf_agent.providers.usage import estimate_usage
from scf_agent.testing import ScriptedModelClient, finish_response, tool_response
from scf_agent.tools import ToolRegistry, ToolResult
from scf_contracts import AgentObjective, ModelRequest, ModelResponse, RunStatus, TokenUsage


class Metered:
    """Each call sends 50 more input tokens than the last and returns 10."""

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        usage = TokenUsage(input_tokens=50 * self.calls, output_tokens=10)
        return ModelResponse(content="ok", usage=usage)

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

    On ``claude-opus-5-5`` ($4 per million input tokens) a call costs $1. With
    ``grow`` each call sends 250k more than the last, so each adds 250k.
    """

    def __init__(self, model: str = "claude-opus-5-5", *, grow: bool = False) -> None:
        self.calls = 0
        self.model = model
        self.grow = grow

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        sent = 250_000 * (self.calls if self.grow else 1)
        return tool_response("noop").model_copy(
            update={"model": self.model, "usage": TokenUsage(input_tokens=sent, output_tokens=0)}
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
    inner = LoopingPriced(model="local-cli:claude", grow=True)
    client = BudgetedModelClient(inner, max_tokens=750_000, max_cost_usd=0.01)
    result = _loop(client).run(AgentObjective(objective="loop forever"))
    assert client.spent_usd == 0.0 and client.priced_calls == 0
    assert inner.calls == 3, "the token budget bounds an unpriced run"
    assert result.status == RunStatus.FAILED
    assert "token budget of 750000 exhausted" in (result.error or "")


def test_a_token_stop_names_what_ran_out_and_how_to_raise_it() -> None:
    client = BudgetedModelClient(
        LoopingPriced(model="local-cli:claude"), max_tokens=1, max_cost_usd=1.0
    )
    client.complete(ModelRequest(model="m"))
    assert client.stop_reason() == (
        "run token budget of 1 exhausted: 250000 tokens of new input and output counted; "
        "raise SCF_AGENT_RUN_TOKEN_BUDGET to allow more"
    )


def test_a_call_is_charged_only_the_input_it_adds() -> None:
    inner = LoopingPriced(model="local-cli:claude")
    client = BudgetedModelClient(inner, max_tokens=300_000)
    for _ in range(5):
        assert client.complete(ModelRequest(model="m")).stop_reason != "budget_exhausted"
    assert client.used_tokens == 250_000, "re-sent context is not charged again"


class GrowingContext:
    """Reports the input a real provider would: the whole request, re-sent every call.

    Reads 30 files of 2,000 characters, one per call, then finishes.
    """

    def __init__(self) -> None:
        self.reported_input: list[int] = []
        self.requests: list[ModelRequest] = []

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        sent = estimate_usage(request, ModelResponse()).input_tokens
        self.reported_input.append(sent)
        n = len(self.reported_input)
        response = (
            tool_response("read", {"path": f"src/f{n}.py"}) if n <= 30 else finish_response("done")
        )
        return response.model_copy(
            update={"usage": TokenUsage(input_tokens=sent, output_tokens=50)}
        )

    def stream(self, request: ModelRequest):  # type: ignore[no-untyped-def]
        return iter(())


def test_a_run_with_many_tool_calls_stays_within_the_default_budget() -> None:
    tools = ToolRegistry()
    tools.add("read", lambda _: ToolResult(ok=True, output="x" * 2_000))
    inner = GrowingContext()
    client = BudgetedModelClient(inner, max_tokens=DEFAULT_RUN_TOKEN_BUDGET)
    result = AgentRunner(client, tools=tools, max_iterations=40).run(
        AgentObjective(objective="read the repository, then change it")
    )
    assert sum(inner.reported_input) > DEFAULT_RUN_TOKEN_BUDGET, (
        "charging the full input of every call would have stopped this run"
    )
    assert result.status == RunStatus.SUCCEEDED, result.error
    assert len(inner.reported_input) == 31
    assert client.used_tokens < DEFAULT_RUN_TOKEN_BUDGET // 4


def test_near_its_budget_a_run_is_asked_to_wrap_up() -> None:
    inner = GrowingContext()
    client = BudgetedModelClient(inner, max_tokens=1_000)
    request = ModelRequest(model="m", system="Be useful.")
    client.complete(request)
    assert inner.requests[-1].system == "Be useful."
    client.used_tokens = 800
    client.complete(request)
    wrapped = inner.requests[-1].system or ""
    assert wrapped.startswith("Be useful.\n\n")
    assert "800 of its 1000-token budget" in wrapped and "call finish" in wrapped


def test_a_crossed_cap_also_refuses_a_stream() -> None:
    client = BudgetedModelClient(LoopingPriced(), max_tokens=10, spend_cap=Crossing(after=0))
    with pytest.raises(ModelClientError, match="spend_cap_reached"):
        client.stream(ModelRequest(model="m"))
