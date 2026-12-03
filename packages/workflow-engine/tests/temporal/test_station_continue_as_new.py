"""A long human-station wait continues as new (#347, spec K "K2").

Each 15-minute wake adds history, so a waiting ``StationWorkflow`` continues as
new before its history nears Temporal's limit, carrying its state, the waiting visit
and its open gate. The limit is lowered here so a short wait spans several executions;
the worker runs unsandboxed so the lowered limit reaches the workflow.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from temporalio.api.enums.v1 import EventType
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from scf_contracts import RunStatus
from scf_workflow.temporal import station_workflow
from scf_workflow.temporal.payloads import CleanupInput, StationGateInput, StationGateResult
from scf_workflow.temporal.station_workflow import StationWorkflow

from .conftest import TASK_QUEUE, Harness
from .test_station_human import Gate, _harness, _start, _until, _waiting

pytestmark = pytest.mark.asyncio

#: About two wakes per execution once the gate is open.
LIMIT = 40


@pytest.fixture(autouse=True)
def _low_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(station_workflow, "HISTORY_LIMIT", LIMIT)


def _worker(h: Harness) -> Worker:
    return Worker(
        h.env.client,
        task_queue=TASK_QUEUE,
        workflows=[StationWorkflow],
        activities=h.activities.register(),
        workflow_runner=UnsandboxedWorkflowRunner(),
    )


async def _executions(h: Harness, run: Any) -> list[Any]:
    """Every execution of the run's workflow, first to last, as histories."""
    client = h.env.client
    wf_id = run.context["temporal_workflow_id"]
    histories, run_id = [], h.handle(run).first_execution_run_id
    while run_id:
        history = await client.get_workflow_handle(wf_id, run_id=run_id).fetch_history()
        histories.append(history)
        last = history.events[-1]
        run_id = None
        if last.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW:
            run_id = last.workflow_execution_continued_as_new_event_attributes.new_execution_run_id
    return histories


async def test_a_wait_longer_than_one_history_decides_on_the_recorded_approval(
    harness: Any,
) -> None:
    gate = Gate()

    def read(inp: StationGateInput) -> StationGateResult:
        if len(gate.reads) == 9:  # decided before the tenth wake
            gate.decision = ("approved", "user:decider")
        return gate.read(inp)

    h: Harness = harness(open_station_gate_fn=gate.open, read_station_gate_fn=read)
    async with _worker(h):
        run = await _start(h)
        assert await h.handle(run).result() == "done"
        histories = await _executions(h, run)

    assert len(histories) >= 3  # the wait spanned several executions
    # Each continued execution stopped within one wake (about 11 events) of the limit.
    assert all(len(hist.events) <= LIMIT + 15 for hist in histories[:-1])
    (opened,) = gate.opened  # one approval request
    assert len(gate.reads) == 10
    assert {(r.state, r.visit, r.expires_at) for r in gate.reads} == {
        ("review", 1, opened.expires_at)
    }
    reports = [(r.state, r.visit, r.status, r.outcome) for r in h.store.reports]
    assert reports == [
        ("review", 1, "running", None),
        ("review", 1, "waiting", None),
        ("review", 1, "succeeded", "approved"),
    ]
    assert h.store.reports[-1].approval_request_id == gate.id
    (moved,) = h.transitions(run)
    assert (moved["from_state"], moved["to_state"], moved["actor"]) == (
        "review",
        "done",
        "user:decider",
    )
    assert run.id is not None
    assert h.engine.get_run(run.id).status is RunStatus.SUCCEEDED
    replayer = Replayer(
        workflows=[StationWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
        data_converter=pydantic_data_converter,
    )
    for history in histories:
        await replayer.replay_workflow(history)


async def test_cancelling_after_continue_as_new_expires_the_gate_and_cleans_up(
    harness: Any, time_skip_env: Any
) -> None:
    gate = Gate()
    cleanups: list[CleanupInput] = []

    def cleanup(inp: CleanupInput) -> bool:
        cleanups.append(inp)
        return True

    h = _harness(harness, gate, cleanup_fn=cleanup)
    async with _worker(h):
        run = await _start(h)
        assert run.id is not None
        await _until(lambda: _waiting(h))
        await time_skip_env.sleep(timedelta(hours=2))  # eight wakes
        await _until(lambda: len(gate.reads) >= 8)
        assert len(await _executions(h, run)) >= 2
        await h.engine.atransition(run.id, "cancel", actor="user:abc", reason="stop")
        assert await h.handle(run).result() == "cancelled"

    # The worker's cleanup expires the open gate with reason ``run_cancelled``.
    assert [(c.actor, c.reason, c.workflow_run_id) for c in cleanups] == [
        ("user:abc", "stop", run.id)
    ]
    assert len(gate.opened) == 1
    last = h.store.reports[-1]
    assert (last.visit, last.status, last.approval_request_id) == (1, "cancelled", gate.id)
    assert h.engine.get_run(run.id).status is RunStatus.CANCELLED
    assert h.transitions(run)[-1]["actor"] == "user:abc"
