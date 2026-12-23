"""Per-model USD pricing + a derived ``cost_usd`` helper (HARD-02).

Cost is **derived and recorded outside the contracts**: ``TokenUsage`` carries only
token counts; the USD amount is computed here and surfaced via the run ``artifacts`` /
observability path, never added to the DTO.

The table maps ``model -> (input_usd_per_mtok, output_usd_per_mtok)``. An unknown
model yields ``0.0`` (cost is best-effort, never a hard failure), so a run
against a model the operator priced elsewhere still records a non-negative cost.
"""

from __future__ import annotations

from scf_contracts import TokenUsage

__all__ = ["MODEL_PRICING", "cost_usd"]

#: USD price per **million** tokens: ``model -> (input, output)``.
#:
#: Anthropic and GPT-6 figures were read on 2026-12-23 from the providers' own pages:
#: https://platform.claude.com/docs/en/about-claude/pricing and
#: https://developers.openai.com/api/docs/pricing (standard tier, short context).
#: The cost ledger prices from the ``model_price`` table; a test keeps the default
#: models the same in both. An absent entry simply costs ``0.0`` (see ``cost_usd``),
#: which is also what a local model costs.
MODEL_PRICING: dict[str, tuple[float, float]] = {
    # --- Anthropic (claude-api reference table) ---------------------------- #
    "claude-fable-5-1": (10.0, 50.0),
    "claude-fable-5": (10.0, 50.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-opus-4-8": (5.0, 25.0),
    "claude-opus-4-7": (5.0, 25.0),
    "claude-opus-4-6": (5.0, 25.0),
    "claude-opus-4-5": (5.0, 25.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-sonnet-4-5": (3.0, 15.0),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-haiku-4-5": (1.0, 5.0),
    # --- OpenAI ------------------------------------------------------------ #
    "gpt-6-astra": (10.0, 50.0),
    "gpt-6.1-sol": (2.0, 10.0),
    "gpt-6-sol": (2.0, 10.0),
    "gpt-6-luna": (0.10, 0.50),
    "gpt-4o": (2.5, 10.0),
    "gpt-4o-mini": (0.15, 0.6),
    "gpt-4.1": (2.0, 8.0),
    "gpt-4.1-mini": (0.4, 1.6),
    "gpt-4.1-nano": (0.1, 0.4),
    "o4-mini": (1.1, 4.4),
    "o3": (2.0, 8.0),
}

#: What a cached token costs, as a share of the input rate (same pages and date). A model
#: not listed here pays the full rate for a read, so an unknown share is never too low.
_CACHE_READ_RATES = {
    **dict.fromkeys(MODEL_PRICING.keys() - {"gpt-4.1-nano", "o4-mini", "o3"}, 0.1),
    "claude-fable-5-1": 0.025,
    "claude-opus-5-5": 0.05,
    "claude-sonnet-5-5": 0.05,
    "gpt-6.1-sol": 0.05,
    "gpt-4o": 0.5,
    "gpt-4o-mini": 0.5,
    "gpt-4.1": 0.25,
    "gpt-4.1-mini": 0.25,
}
#: A write to the cache SCF asks for: Anthropic's 5 minutes, OpenAI's 30.
_CACHE_WRITE_RATE = 1.25


def cost_usd(model: str, usage: TokenUsage | None) -> float:
    """Return the derived USD cost of ``usage`` for ``model``.

    The cached parts of ``input_tokens`` are priced at their own share of the input
    rate. An unknown model or ``None`` usage yields ``0.0``.
    """
    if usage is None:
        return 0.0
    pricing = MODEL_PRICING.get(model)
    if pricing is None:
        return 0.0
    input_rate, output_rate = pricing
    read, write = usage.cache_read_tokens, usage.cache_write_tokens
    billed_input = (
        max(usage.input_tokens - read - write, 0)
        + read * _CACHE_READ_RATES.get(model, 1.0)
        + write * _CACHE_WRITE_RATE
    )
    return (billed_input * input_rate + usage.output_tokens * output_rate) / 1_000_000.0
