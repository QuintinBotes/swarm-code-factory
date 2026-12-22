"""A step listener never fails a run, but a time limit raised in it still stops the run (#635)."""

from __future__ import annotations

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from scf_agent.state import AgentState
from scf_contracts import AgentObjective, Step


class _OutOfTime(BaseException):
    pass


def _state_whose_listener_raises(exc: BaseException) -> AgentState:
    def listener(_step: Step) -> None:
        raise exc

    return AgentState(objective=AgentObjective(objective="o"), on_step=listener)


def test_a_failing_listener_is_ignored_and_the_step_kept() -> None:
    state = _state_whose_listener_raises(RuntimeError("the event store is down"))
    state.add_step(Step(thought="t"))
    assert [s.thought for s in state.steps] == ["t"]


@pytest.mark.parametrize("exc", [SoftTimeLimitExceeded(), _OutOfTime()])
def test_a_time_limit_raised_while_a_step_is_saved_stops_the_run(exc: BaseException) -> None:
    state = _state_whose_listener_raises(exc)
    with pytest.raises(type(exc)):
        state.add_step(Step(thought="t"))
    assert [s.thought for s in state.steps] == ["t"]  # kept for the escalation's trace
