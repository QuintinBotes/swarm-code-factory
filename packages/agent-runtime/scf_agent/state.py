"""Mutable state carried through the agent graph."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from scf_agent.providers.usage import UsageAccumulator
from scf_contracts import AgentObjective, ModelMessage, ModelToolCall, RunStopReason, Step

try:  # Celery's soft time limit is an Exception: a step listener must not swallow it (#635)
    from celery.exceptions import SoftTimeLimitExceeded
except ImportError:  # pragma: no cover - the runtime without Celery

    class SoftTimeLimitExceeded(Exception):  # type: ignore[no-redef]
        """Never raised: stands in when Celery is not installed."""


__all__ = ["AgentState"]


@dataclass
class AgentState:
    """The single value threaded through plan -> act -> observe nodes."""

    objective: AgentObjective
    system: str = ""
    messages: list[ModelMessage] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)

    #: Tool calls the model emitted that are still pending dispatch.
    pending: list[ModelToolCall] = field(default_factory=list)
    last_content: str = ""
    iteration: int = 0
    max_iterations: int = 40
    finished: bool = False

    # Accumulated outcome.
    output: str | None = None
    summary: str | None = None
    confidence: float | None = None
    needs_human: bool = False
    acceptance_satisfied: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    error: str | None = None
    #: Why the run stopped short, and the same in a sentence (#639).
    stop_reason: RunStopReason | None = None
    stop_detail: str | None = None
    policy_denied: bool = False
    #: Tools the model called that the run does not have.
    missing_tools: dict[str, None] = field(default_factory=dict)
    tool_failures: dict[str, int] = field(default_factory=dict)
    artifacts: dict[str, object] = field(default_factory=dict)

    #: Per-run token/cost aggregation (HARD-02) and the real model id the
    #: provider reported (used to price the run); ``None`` until a response
    #: carries a model.
    usage: UsageAccumulator = field(default_factory=UsageAccumulator)
    model_name: str | None = None

    #: Called with every step as it is recorded (run events, ADR-0013). A
    #: listener that raises is logged and ignored: observing never fails a run.
    #: A time limit (Celery's soft limit, or any ``BaseException``) still stops it.
    on_step: Callable[[Step], None] | None = None

    def stop(self, reason: RunStopReason, detail: str) -> None:
        """Record why the run stopped short; the first reason stands."""
        if self.stop_reason is None:
            self.stop_reason, self.stop_detail = reason, detail

    def add_step(self, step: Step) -> Step:
        step.index = len(self.steps)
        self.steps.append(step)
        if self.on_step is not None:
            try:
                self.on_step(step)
            except SoftTimeLimitExceeded:
                raise  # the run is out of time, so it must stop and escalate
            except Exception:
                logging.getLogger("scf_agent.state").exception("step listener failed")
        return step
