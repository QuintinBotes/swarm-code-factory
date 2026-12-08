"""Per-run token budgets, enforced before every model call (ADR-0008).

A budget is a hard stop, not a report: once a run has spent its tokens the next
call returns ``stop_reason="budget_exhausted"``, which the runtime treats as a
provider failure and fails the run visibly. Providers that report no usage
(local CLIs) are charged an estimate of four characters per token — unpriced,
never free.

Two currency caps stop a run the same way (#230): the run's own cap on its priced
spend, and a ``spend_cap`` check of the hard caps over its workspace and project.
Unpriced usage counts toward neither; the token budget still bounds it, and its
stop reason says the currency cap could not be applied.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

from scf_agent.providers.base import ModelClientError
from scf_agent.providers.pricing import MODEL_PRICING, cost_usd
from scf_contracts import ModelClient, ModelRequest, ModelResponse, ModelStreamEvent

#: Default per-run cap when the deployment sets none.
DEFAULT_RUN_TOKEN_BUDGET = 200_000

_CHARS_PER_TOKEN = 4


def _estimate(request: ModelRequest, response: ModelResponse) -> int:
    chars = len(request.system or "") + len(response.content)
    chars += sum(len(str(message.content)) for message in request.messages)
    return -(-chars // _CHARS_PER_TOKEN)


class BudgetedModelClient:
    """Wrap a :class:`ModelClient` so a run stops at ``max_tokens`` or a currency cap.

    ``max_cost_usd`` caps the run's own priced spend. ``spend_cap`` returns why a
    hard cap over the run's scope is spent, or ``None``; it is asked before every
    call and must bound its own reads (see ``scf_worker.agent_runner``).
    """

    def __init__(
        self,
        inner: ModelClient,
        *,
        max_tokens: int,
        max_cost_usd: float | None = None,
        spend_cap: Callable[[], str | None] | None = None,
    ) -> None:
        if max_tokens <= 0:
            raise ValueError("a run token budget must be positive")
        self._inner = inner
        self.max_tokens = max_tokens
        self.used_tokens = 0
        self.estimated = False
        self.max_cost_usd = max_cost_usd
        self.spend_cap = spend_cap
        self.spent_usd = 0.0
        self.priced_calls = 0
        self.unpriced_calls = 0

    @property
    def exhausted(self) -> bool:
        return self.used_tokens >= self.max_tokens

    def stop_reason(self) -> str | None:
        """Why the next call must not reach the provider, or ``None``."""
        if self.exhausted:
            reason = f"run token budget of {self.max_tokens} exhausted"
            currency_capped = self.max_cost_usd is not None or self.spend_cap is not None
            if currency_capped and self.unpriced_calls and not self.priced_calls:
                reason += "; the spend cap could not be applied: the run's usage is unpriced"
            return reason
        if self.max_cost_usd is not None and self.spent_usd >= self.max_cost_usd:
            return (
                f"run_cost_cap_reached: the run spent ${self.spent_usd:.4f} "
                f"of its ${self.max_cost_usd:.4f} cap"
            )
        return self.spend_cap() if self.spend_cap is not None else None

    def complete(self, request: ModelRequest) -> ModelResponse:
        reason = self.stop_reason()
        if reason is not None:
            return ModelResponse(content=reason, stop_reason="budget_exhausted")
        response = self._inner.complete(request)
        if response.usage is not None:
            self.used_tokens += response.usage.input_tokens + response.usage.output_tokens
        else:
            self.used_tokens += _estimate(request, response)
            self.estimated = True
        model = response.model or request.model
        if response.usage is not None and model in MODEL_PRICING:
            self.spent_usd += cost_usd(model, response.usage)
            self.priced_calls += 1
        else:
            self.unpriced_calls += 1
        return response

    def stream(self, request: ModelRequest) -> Iterator[ModelStreamEvent]:
        reason = self.stop_reason()
        if reason is not None:
            raise ModelClientError(reason)
        return self._inner.stream(request)


__all__ = ["DEFAULT_RUN_TOKEN_BUDGET", "BudgetedModelClient"]
