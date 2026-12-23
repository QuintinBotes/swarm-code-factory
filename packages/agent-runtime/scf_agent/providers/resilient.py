"""Wait out a busy model provider, then fall back to a second model (#944).

A rate limit or an outage used to fail the run. This client waits, for as long as the
provider's ``Retry-After`` asks, else longer each time, while the run has time left, and
then moves to the fallback model when one is configured. The move is for good: a run that
went back and forth would leave no clear answer to which model wrote its change.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

from scf_agent.providers.base import (
    ModelClientError,
    ModelCreditExhausted,
    ModelProviderBusy,
)
from scf_contracts import (
    PROVIDER_FAILURE_STOP_REASONS,
    ModelClient,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
)

__all__ = ["ResilientModelClient"]

_logger = logging.getLogger("scf_agent.providers.resilient")

#: The most one model call waits in all: with no fallback, and before it moves to one.
MAX_WAIT_S = 300.0
MAX_WAIT_BEFORE_FALLBACK_S = 30.0
#: The longest wait the provider did not ask for.
MAX_BACKOFF_S = 60.0
#: What a wait leaves of the run's time for the call after it.
RESERVE_S = 30.0


class ResilientModelClient:
    """``inner`` with waits on a busy provider and an optional fallback model.

    ``seconds_left`` is how much time the run has when the client is made (``None``: no
    limit known). ``on_event`` hears of each wait and of the fallback, as a dict of plain
    values with a ``kind`` and a ``text``.
    """

    def __init__(
        self,
        inner: ModelClient,
        *,
        provider: str,
        model: str,
        seconds_left: float | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.inner = inner
        #: The provider and model that answer now: the fallback's once it took over.
        self.provider = provider
        self.model = model
        #: The fallback that took over: ``from``, ``to``, ``provider`` and ``reason``.
        self.fell_back: dict[str, str] | None = None
        self.on_event: Callable[[dict[str, Any]], None] | None = None
        self._fallback: tuple[ModelClient, str, str] | None = None
        #: A supervised run's parallel roles share one client.
        self._lock = threading.Lock()
        self._sleep = sleep
        self._clock = clock
        self._deadline = None if seconds_left is None else clock() + seconds_left

    def set_fallback(self, client: ModelClient, *, provider: str, model: str) -> None:
        """Use ``client`` once the first model stays busy or refuses for want of credit."""
        self._fallback = (client, provider, model)

    def complete(self, request: ModelRequest) -> ModelResponse:
        waited, tries = 0.0, 0
        while True:
            with self._lock:
                answering, sent = self.inner, self._for_current(request)
            try:
                response = answering.complete(sent)
            except (ModelProviderBusy, ModelCreditExhausted) as exc:
                wait = self._next_wait(exc, waited=waited, tries=tries)
                if wait is None:
                    if not self._fall_back(answering, str(exc)):
                        raise
                    waited, tries = 0.0, 0
                    continue
                waited, tries = waited + wait, tries + 1
            else:
                # A local CLI cannot raise: it reports a failed turn as its stop reason.
                failed = response.stop_reason in PROVIDER_FAILURE_STOP_REASONS
                if failed and self._fall_back(answering, f"{response.stop_reason}"):
                    continue
                return response
            # Outside the ``try``: the run's time limit can end a wait, and must be seen.
            self._note(
                {
                    "kind": "model_retry",
                    "text": f"{self.model} is busy; trying again in {wait:.0f} s",
                    "model": self.model,
                    "wait_seconds": round(wait, 1),
                }
            )
            self._sleep(wait)

    def stream(self, request: ModelRequest) -> Iterator[ModelStreamEvent]:
        # The runtime drives the loop through ``complete``.
        return self.inner.stream(self._for_current(request))

    def _for_current(self, request: ModelRequest) -> ModelRequest:
        """A model pinned for the first provider means nothing to the fallback's."""
        return request if self.fell_back is None else request.model_copy(update={"model": ""})

    def _next_wait(self, exc: ModelClientError, *, waited: float, tries: int) -> float | None:
        """How long to wait before trying again, or ``None`` to give up on this model."""
        if not isinstance(exc, ModelProviderBusy):
            return None
        wait = exc.retry_after
        if wait is None:  # spread out, so runs that failed together do not return together
            wait = min(MAX_BACKOFF_S, 2.0**tries) * random.uniform(0.5, 1.0)  # nosec B311  # jitter
        most = MAX_WAIT_S if self._fallback is None else MAX_WAIT_BEFORE_FALLBACK_S
        if waited + wait > most:
            return None
        if self._deadline is not None and self._clock() + wait > self._deadline - RESERVE_S:
            return None
        return wait

    def _fall_back(self, failed: ModelClient, reason: str) -> bool:
        """Move to the fallback; whether there is another model to try."""
        with self._lock:
            if failed is not self.inner:
                return True  # a parallel role of the same run moved already
            if self._fallback is None:
                return False
            first = self.model
            self.inner, self.provider, self.model = self._fallback
            self._fallback = None
            self.fell_back = {
                "from": first,
                "to": self.model,
                "provider": self.provider,
                "reason": reason[:500],
            }
        text = f"{first} did not answer; the run goes on with {self.model}"
        self._note({"kind": "model_fallback", "text": text, **self.fell_back})
        return True

    def _note(self, event: dict[str, Any]) -> None:
        _logger.warning("%s", event["text"])
        if self.on_event is not None:
            self.on_event(event)
