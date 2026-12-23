"""Per-run token + cost aggregation (HARD-02).

``UsageAccumulator`` sums ``TokenUsage`` across the turns of a single agent run
and renders a serialisable ``model_usage`` artifact. Cost (USD) lives here and on the
open ``AgentRunResult.artifacts`` dict, never on the ``TokenUsage`` DTO.
"""

from __future__ import annotations

from typing import Any

from scf_agent.providers.pricing import cost_usd
from scf_contracts import ModelRequest, ModelResponse, TokenUsage

__all__ = ["UsageAccumulator", "add_usage", "estimate_usage"]

_CHARS_PER_TOKEN = 4


def _tokens(chars: int) -> int:
    return -(-chars // _CHARS_PER_TOKEN)


def estimate_usage(request: ModelRequest, response: ModelResponse) -> TokenUsage:
    """Four characters a token, for a provider that reports no usage (local CLIs)."""
    sent = len(request.system or "") + sum(len(str(m.content)) for m in request.messages)
    return TokenUsage(input_tokens=_tokens(sent), output_tokens=_tokens(len(response.content)))


def add_usage(a: TokenUsage | None, b: TokenUsage | None) -> TokenUsage | None:
    """``a + b``; ``None`` only when neither reports usage."""
    if a is None or b is None:
        return a or b
    return TokenUsage(
        input_tokens=a.input_tokens + b.input_tokens,
        output_tokens=a.output_tokens + b.output_tokens,
        cache_read_tokens=a.cache_read_tokens + b.cache_read_tokens,
        cache_write_tokens=a.cache_write_tokens + b.cache_write_tokens,
    )


class UsageAccumulator:
    """Accumulates per-turn token usage into a per-run total + derived cost."""

    def __init__(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0
        self.calls = 0
        #: Turns whose tokens are an estimate: they count, but are never priced (#637).
        self.estimated_calls = 0
        #: Reported usage by model: a run may change model (#944).
        self._reported: dict[str | None, TokenUsage] = {}

    def add(
        self,
        usage: TokenUsage | None,
        *,
        estimated: bool = False,
        model: str | None = None,
    ) -> None:
        """Fold one model turn's usage into the running total.

        A turn is always counted (``calls`` increments even when a provider
        returns no ``usage``), so ``calls`` equals the number of model turns.
        ``estimated`` marks ``usage`` as an estimate rather than a provider's report.
        ``model`` is the one that answered, when the provider named it.
        """
        if usage is not None:
            self.input_tokens += usage.input_tokens
            self.output_tokens += usage.output_tokens
            if estimated:
                self.estimated_calls += 1
        if not estimated:
            self._reported[model] = add_usage(self._reported.get(model), usage) or TokenUsage()
        self.calls += 1

    def to_artifact(self, model: str) -> dict[str, Any]:
        """The ``artifacts['model_usage']`` payload; ``model`` prices the turns naming none."""
        return {
            "model": model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": sum(
                cost_usd(named or model, usage) for named, usage in self._reported.items()
            ),
            "calls": self.calls,
            "cache_read_input_tokens": sum(
                usage.cache_read_tokens for usage in self._reported.values()
            ),
            "cache_write_input_tokens": sum(
                usage.cache_write_tokens for usage in self._reported.values()
            ),
            "estimated_calls": self.estimated_calls,
        }
