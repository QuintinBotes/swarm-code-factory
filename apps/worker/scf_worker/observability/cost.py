"""Each model call an agent run makes, recorded in the cost ledger (#467).

Like the GenAI span wrapper, :class:`MeteredModelClient` wraps the model client
from the outside, so ``scf_agent`` needs no dependency on ``scf_obs``. It sits
innermost, directly over the provider client, so it sees exactly the calls that
reached a model: a call the token budget refuses never gets here.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from scf_agent.providers import ResilientModelClient
from scf_contracts import ModelClient, ModelRequest, ModelResponse, ModelStreamEvent
from scf_obs.cost.models import ModelUsage

__all__ = ["MeteredModelClient", "RunCostScope", "UsageSink"]


class UsageSink(Protocol):
    """Where a call's usage goes: the process ``UsageMeter``, or a run process's record (#472)."""

    def record(self, usage: ModelUsage) -> object: ...


@dataclass(frozen=True)
class RunCostScope:
    """Which meter a run's calls go through, and the ledger keys they carry."""

    meter: UsageSink
    workspace_id: uuid.UUID
    #: ``None`` for model calls no run row stands for: a run's checks, whose verifier and
    #: reviewer runs are recorded after the calls, and a scheduled benchmark case (#627).
    agent_run_id: uuid.UUID | None
    task_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None
    workflow_run_id: uuid.UUID | None = None


class MeteredModelClient:
    """A ``ModelClient`` that records one ``cost_event`` per ``complete`` call."""

    def __init__(
        self, inner: ModelClient, scope: RunCostScope, *, provider: str, model: str | None
    ) -> None:
        self._inner = inner
        self._scope = scope
        self._provider = provider
        #: The model the client runs when a request pins none.
        self._model = model

    def complete(self, request: ModelRequest) -> ModelResponse:
        response = self._inner.complete(request)
        scope, usage = self._scope, response.usage
        inner = self._inner  # after a fallback the call was another provider's (#944)
        provider = inner.provider if isinstance(inner, ResilientModelClient) else self._provider
        # A local CLI reports no tokens: the call is still recorded, unpriced.
        scope.meter.record(
            ModelUsage(
                workspace_id=scope.workspace_id,
                # A fresh id per call: a re-run's real calls are new spend, never dedups.
                request_id=uuid.uuid4().hex,
                provider=provider,
                model=response.model or request.model or self._model or "unknown",
                prompt_tokens=usage.input_tokens if usage else 0,
                completion_tokens=usage.output_tokens if usage else 0,
                cache_read_tokens=usage.cache_read_tokens if usage else 0,
                cache_write_tokens=usage.cache_write_tokens if usage else 0,
                occurred_at=datetime.now(UTC),
                agent_run_id=scope.agent_run_id,
                workflow_run_id=scope.workflow_run_id,
                task_id=scope.task_id,
                project_id=scope.project_id,
            )
        )
        return response

    def stream(self, request: ModelRequest) -> Iterator[ModelStreamEvent]:
        # The runtime drives the loop through ``complete``.
        return self._inner.stream(request)
