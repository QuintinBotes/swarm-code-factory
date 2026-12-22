"""Per-run token + cost aggregation (HARD-02).

``UsageAccumulator`` sums ``TokenUsage`` across the turns of a single agent run
and renders a serialisable ``model_usage`` artifact. Cost (USD) and cache-read
counts live here and on the open ``AgentRunResult.artifacts`` dict — never on the
frozen ``TokenUsage`` DTO.
"""

from __future__ import annotations

from typing import Any

from scf_agent.providers.pricing import cost_usd
from scf_contracts import ModelRequest, ModelResponse, TokenUsage

__all__ = ["UsageAccumulator", "estimate_usage"]

_CHARS_PER_TOKEN = 4


def _tokens(chars: int) -> int:
    return -(-chars // _CHARS_PER_TOKEN)


def estimate_usage(request: ModelRequest, response: ModelResponse) -> TokenUsage:
    """Four characters a token, for a provider that reports no usage (local CLIs)."""
    sent = len(request.system or "") + sum(len(str(m.content)) for m in request.messages)
    return TokenUsage(input_tokens=_tokens(sent), output_tokens=_tokens(len(response.content)))


class UsageAccumulator:
    """Accumulates per-turn token usage into a per-run total + derived cost."""

    def __init__(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_read_input_tokens = 0
        self.calls = 0
        #: Turns whose tokens are an estimate: they count, but are never priced (#637).
        self.estimated_calls = 0
        #: Reported ``[input, output, cache read]`` by model: a run may change model (#944).
        self._reported: dict[str | None, list[int]] = {}

    def add(
        self,
        usage: TokenUsage | None,
        *,
        cache_read_tokens: int = 0,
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
            reported = self._reported.setdefault(model, [0, 0, 0])
            reported[0] += usage.input_tokens if usage else 0
            reported[1] += usage.output_tokens if usage else 0
            reported[2] += cache_read_tokens
        self.cache_read_input_tokens += cache_read_tokens
        self.calls += 1

    def to_artifact(self, model: str) -> dict[str, Any]:
        """The ``artifacts['model_usage']`` payload; ``model`` prices the turns naming none."""
        return {
            "model": model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": sum(
                cost_usd(
                    named or model,
                    TokenUsage(input_tokens=sent, output_tokens=got),
                    cache_read_tokens=cached,
                )
                for named, (sent, got, cached) in self._reported.items()
            ),
            "calls": self.calls,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "estimated_calls": self.estimated_calls,
        }
