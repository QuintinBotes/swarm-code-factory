"""Per-run token budgets, enforced before every model call (ADR-0008).

A budget is a hard stop, not a report: once a run has spent its tokens the next
call returns ``stop_reason="budget_exhausted"``, which the runtime treats as a
provider failure and fails the run visibly. Providers that report no usage
(local CLIs) are charged an estimate of four characters per token — unpriced,
never free.

A call is charged what it adds (#637): the growth of the input it sends over the
previous call's, plus its output. Every call re-sends the whole conversation, so
charging the full input each time made the budget grow with the square of the
number of calls, and a run that read 30 files could not afford to edit. Re-sent
context stays bounded: the runtime caps the number of model calls
(``max_iterations``), and the currency caps below price every token a priced
call reports. Past :data:`WRAP_UP_AT` of the budget each call asks the model to
wrap up, so a run near its cap finishes with its work instead of failing.

Two currency caps stop a run the same way (#230): the run's own cap on its priced
spend, and a ``spend_cap`` check of the hard caps over its workspace and project.
Unpriced usage counts toward neither; the token budget still bounds it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

from scf_agent.providers.base import ModelClientError
from scf_agent.providers.pricing import MODEL_PRICING, cost_usd
from scf_agent.providers.usage import estimate_usage
from scf_contracts import ModelClient, ModelRequest, ModelResponse, ModelStreamEvent

#: Default per-run cap when the deployment sets none.
DEFAULT_RUN_TOKEN_BUDGET = 200_000

#: The share of the budget past which each call asks the model to wrap up.
WRAP_UP_AT = 0.8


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
        #: The input the previous call sent; the next call is charged only its growth.
        self._last_input = 0

    @property
    def exhausted(self) -> bool:
        return self.used_tokens >= self.max_tokens

    def stop_reason(self) -> str | None:
        """Why the next call must not reach the provider, or ``None``."""
        if self.exhausted:
            return (
                f"run token budget of {self.max_tokens} exhausted: {self.used_tokens} tokens "
                "of new input and output counted; raise SCF_AGENT_RUN_TOKEN_BUDGET to allow more"
            )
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
        if self.used_tokens >= self.max_tokens * WRAP_UP_AT:
            request = request.model_copy(update={"system": self._wrap_up(request.system)})
        response = self._inner.complete(request)
        usage = response.usage
        if usage is None:
            usage = estimate_usage(request, response)
            self.estimated = True
        self.used_tokens += max(0, usage.input_tokens - self._last_input) + usage.output_tokens
        self._last_input = usage.input_tokens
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

    def _wrap_up(self, system: str | None) -> str:
        note = (
            f"This run has used {self.used_tokens} of its {self.max_tokens}-token budget "
            "and stops when it is spent. Wrap up now: explore no further, complete the "
            "change you are making if it is small, then call finish with a summary and a "
            "hand-off of anything left undone."
        )
        return f"{system}\n\n{note}" if system else note


__all__ = ["DEFAULT_RUN_TOKEN_BUDGET", "WRAP_UP_AT", "BudgetedModelClient"]
