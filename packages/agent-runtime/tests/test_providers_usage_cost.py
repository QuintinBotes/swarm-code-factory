"""HARD-02 AC4/AC5: usage accounting + per-run aggregation into ``model_usage``."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from scf_agent import AgentRunner
from scf_agent.providers import MODEL_PRICING, UsageAccumulator, cost_usd
from scf_agent.tools import FINISH_TOOL, ToolRegistry, ToolResult
from scf_contracts import (
    AgentObjective,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    ModelToolCall,
    RunStatus,
    TokenUsage,
)

_MODEL = "claude-opus-4-8"


def test_cost_usd_matches_pricing_table() -> None:
    usage = TokenUsage(input_tokens=1000, output_tokens=500)
    in_rate, out_rate = MODEL_PRICING[_MODEL]
    expected = (1000 * in_rate + 500 * out_rate) / 1_000_000
    assert cost_usd(_MODEL, usage) == expected


def test_cost_usd_cache_reads_lower_cost() -> None:
    usage = TokenUsage(input_tokens=1000, output_tokens=500)
    more = TokenUsage(input_tokens=5000, output_tokens=500)
    cached = more.model_copy(update={"cache_read_tokens": 4000})
    assert cost_usd(_MODEL, usage) < cost_usd(_MODEL, cached) < cost_usd(_MODEL, more)


@pytest.mark.parametrize(
    ("model", "read_usd", "write_usd"),
    [
        ("claude-fable-5-1", 0.25, 12.5),
        ("claude-opus-4-8", 0.5, 6.25),
        ("claude-opus-5-5", 0.2, 5.0),
        ("claude-sonnet-5-5", 0.1, 2.5),
        ("gpt-6.1-sol", 0.1, 2.5),
        ("gpt-6-astra", 1.0, 12.5),
        ("o3", 2.0, 2.5),  # no share known: a read is never cheaper than plain input
    ],
)
def test_a_cached_token_costs_the_model_s_published_price(
    model: str, read_usd: float, write_usd: float
) -> None:
    million = 1_000_000
    read = TokenUsage(input_tokens=million, cache_read_tokens=million)
    write = TokenUsage(input_tokens=million, cache_write_tokens=million)
    assert cost_usd(model, read) == pytest.approx(read_usd)
    assert cost_usd(model, write) == pytest.approx(write_usd)


def test_a_runs_total_prices_cached_tokens_of_every_turn() -> None:
    acc = UsageAccumulator()
    for read, write in ((0, 4000), (4000, 0)):
        turn = TokenUsage(input_tokens=5000, cache_read_tokens=read, cache_write_tokens=write)
        acc.add(turn, model="claude-sonnet-5-5")
    artifact = acc.to_artifact(_MODEL)
    # 2,000 plain at $2, 4,000 read at $0.10 and 4,000 written at $2.50 a million.
    assert artifact["cost_usd"] == pytest.approx(0.0144)
    assert artifact["cache_read_input_tokens"] == artifact["cache_write_input_tokens"] == 4000


def test_unknown_model_costs_zero() -> None:
    assert cost_usd("forge-fake-model", TokenUsage(input_tokens=9, output_tokens=9)) == 0.0


def test_accumulator_single_turn_artifact() -> None:
    acc = UsageAccumulator()
    acc.add(TokenUsage(input_tokens=42, output_tokens=17))
    artifact = acc.to_artifact(_MODEL)
    assert artifact["input_tokens"] == 42
    assert artifact["output_tokens"] == 17
    assert artifact["calls"] == 1
    assert artifact["cost_usd"] == cost_usd(_MODEL, TokenUsage(input_tokens=42, output_tokens=17))


class _UsageClient:
    """A fake ``ModelClient`` that returns a scripted response (with usage) per turn."""

    def __init__(self, responses: list[ModelResponse]) -> None:
        self._responses = responses
        self._index = 0

    def complete(self, request: ModelRequest) -> ModelResponse:
        response = self._responses[self._index]
        self._index += 1
        return response

    def stream(self, request: ModelRequest) -> Iterator[ModelStreamEvent]:  # pragma: no cover
        yield ModelStreamEvent(type="text", text="", delta="")


def test_per_run_aggregation_sums_tokens_and_counts_turns() -> None:
    registry = ToolRegistry()
    registry.add("echo", lambda _a: ToolResult(ok=True, output="echoed"))
    client = _UsageClient(
        [
            ModelResponse(
                stop_reason="tool_use",
                model=_MODEL,
                tool_calls=[ModelToolCall(name="echo", arguments={})],
                usage=TokenUsage(input_tokens=10, output_tokens=5),
            ),
            ModelResponse(
                stop_reason="tool_use",
                model=_MODEL,
                tool_calls=[
                    ModelToolCall(name=FINISH_TOOL, arguments={"output": "done", "confidence": 0.9})
                ],
                usage=TokenUsage(input_tokens=20, output_tokens=7),
            ),
        ]
    )
    runner = AgentRunner(client, tools=registry)
    result = runner.run(AgentObjective(objective="aggregate usage"))

    assert result.status == RunStatus.SUCCEEDED
    usage = result.artifacts["model_usage"]
    assert usage["input_tokens"] == 30
    assert usage["output_tokens"] == 12
    assert usage["calls"] == 2  # one model turn per plan/observe call
    assert usage["cost_usd"] == cost_usd(_MODEL, TokenUsage(input_tokens=30, output_tokens=12))
    assert usage["estimated_calls"] == 0


def test_a_provider_reporting_no_usage_shows_its_estimated_tokens_unpriced() -> None:
    """#637: ``model_usage`` shows the tokens the budget counts, never as zero."""
    registry = ToolRegistry()
    registry.add("echo", lambda _a: ToolResult(ok=True, output="e" * 400))
    client = _UsageClient(
        [
            # A priced model id: an estimate is still never priced.
            ModelResponse(
                content="x" * 40,
                model=_MODEL,
                tool_calls=[ModelToolCall(name="echo", arguments={})],
            ),
            ModelResponse(
                model=_MODEL,
                tool_calls=[ModelToolCall(name=FINISH_TOOL, arguments={"output": "done"})],
                usage=TokenUsage(input_tokens=200, output_tokens=10),
            ),
        ]
    )
    result = AgentRunner(client, tools=registry).run(AgentObjective(objective="estimate usage"))

    usage = result.artifacts["model_usage"]
    assert usage["estimated_calls"] == 1 and usage["calls"] == 2
    assert usage["input_tokens"] > 200 and usage["output_tokens"] == 10 + 10
    assert usage["cost_usd"] == cost_usd(_MODEL, TokenUsage(input_tokens=200, output_tokens=10))


def test_a_failed_turn_is_not_estimated() -> None:
    client = _UsageClient([ModelResponse(stop_reason="budget_exhausted", content="spent")])
    result = AgentRunner(client).run(AgentObjective(objective="stop at once"))

    usage = result.artifacts["model_usage"]
    assert result.status == RunStatus.FAILED
    assert usage["input_tokens"] == 0 and usage["estimated_calls"] == 0
