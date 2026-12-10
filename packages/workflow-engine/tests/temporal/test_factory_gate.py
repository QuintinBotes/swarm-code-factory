"""A paused factory parks a run between stations until it resumes (#610)."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from scf_contracts import RunStatus, WorkflowState
from scf_workflow.temporal.activities import WorkflowActivities
from scf_workflow.temporal.payloads import (
    AgentRunResultDTO,
    FactoryGateInput,
    RunAgentInput,
    ServiceStationInput,
    ServiceStationResult,
)

LINE = """\
workflow: two_stations
dsl_version: "2"
initial: prepare
terminals: {done: succeeded}
stations:
  prepare: {kind: service, service: forge.prepare_worktree, inputs: {repo: task.repo}}
  again: {kind: service, service: forge.prepare_worktree, inputs: {repo: task.repo}}
transitions:
  - {from: prepare, to: again, when: succeeded}
  - {from: again, to: done, when: succeeded}
"""


class Factory:
    """The pause a test turns on and off, and the questions the gate was asked."""

    def __init__(self) -> None:
        self.paused = False
        self.asked: list[FactoryGateInput] = []

    def __call__(self, inp: FactoryGateInput) -> bool:
        self.asked.append(inp)
        return self.paused

    async def asked_times(self, count: int) -> None:
        for _ in range(300):
            if len(self.asked) >= count:
                return
            await asyncio.sleep(0.02)
        raise AssertionError(f"the gate was asked {len(self.asked)} times, not {count}")


async def _to_the_agent(h: Any, factory: Factory) -> Any:
    """A run whose factory pauses while a person reads its spec."""
    run = await h.start()
    await h.wait_awaiting(run, {"spec_approved_by_human"})
    factory.paused = True
    factory.asked.clear()
    await h.engine.atransition(run.id, "spec_approved_by_human")
    return run


@pytest.mark.asyncio
async def test_a_paused_run_waits_before_its_agent_and_goes_on_when_resumed(harness: Any) -> None:
    factory = Factory()
    agents: list[RunAgentInput] = []

    def run_agent(inp: RunAgentInput) -> AgentRunResultDTO:
        agents.append(inp)
        return AgentRunResultDTO(agent_run_id=uuid.uuid4(), status="succeeded")

    h = harness(factory_paused_fn=factory, run_agent_fn=run_agent)
    async with h.worker():
        run = await _to_the_agent(h, factory)
        await factory.asked_times(1)
        await h.env.sleep(120)
        await factory.asked_times(2)  # asked again and again, and still paused
        assert agents == []
        assert {(a.workflow_run_id, a.workspace_id) for a in factory.asked} == {
            (run.id, h.workspace_id)
        }

        factory.paused = False
        await h.env.sleep(60)
        await h.wait_awaiting(run, {"review_approved_by_human"})
        assert len(agents) == 1
        await h.engine.atransition(
            run.id, "review_approved_by_human", ci_status_green=True, spec_validated=True
        )
        assert (await h.handle(run).result()).final_state == WorkflowState.CLOSED


@pytest.mark.asyncio
async def test_a_run_parked_by_a_pause_can_be_cancelled(harness: Any) -> None:
    factory = Factory()
    h = harness(factory_paused_fn=factory)
    async with h.worker():
        run = await _to_the_agent(h, factory)
        await factory.asked_times(1)
        await h.engine.atransition(run.id, "cancel", actor="user:abc", reason="factory_paused")
        await h.handle(run).result()
    assert h.engine.get_run(run.id).status is RunStatus.CANCELLED


async def _parked_line(harness: Any, factory: Factory) -> tuple[Any, list[ServiceStationInput]]:
    """A line whose factory pauses while its first station runs."""
    visits: list[ServiceStationInput] = []

    def prepare(inp: ServiceStationInput) -> ServiceStationResult:
        visits.append(inp)
        factory.paused = len(visits) == 1
        return ServiceStationResult()

    return harness(
        factory_paused_fn=factory, service_bodies={"forge.prepare_worktree": prepare}
    ), visits


async def _start_line(h: Any) -> Any:
    return await h.engine.astart(
        uuid.uuid4(),
        "a_line",
        definition_revision_id=uuid.uuid4(),
        dsl_yaml=LINE,
        task={"id": "t", "title": "t", "key": "T-1", "description": "", "repo": "acme/app"},
    )


@pytest.mark.asyncio
async def test_a_line_finishes_its_station_then_waits_before_the_next(harness: Any) -> None:
    factory = Factory()
    h, visits = await _parked_line(harness, factory)
    async with h.worker():
        run = await _start_line(h)
        await factory.asked_times(2)
        assert len(visits) == 1  # the station in flight finished; the next one waits
        factory.paused = False
        assert await h.handle(run).result() == "done"
    assert len(visits) == 2


@pytest.mark.asyncio
async def test_a_parked_line_can_be_cancelled(harness: Any) -> None:
    factory = Factory()
    h, visits = await _parked_line(harness, factory)
    async with h.worker():
        run = await _start_line(h)
        await factory.asked_times(2)
        await h.engine.atransition(run.id, "cancel", actor="user:abc", reason="factory_paused")
        assert await h.handle(run).result() == "cancelled"
    assert len(visits) == 1


def test_a_worker_without_the_gate_refuses_instead_of_running() -> None:
    inp = FactoryGateInput(workflow_run_id=uuid.uuid4(), workspace_id=uuid.uuid4())
    with pytest.raises(Exception, match=r"scf\.factory_gate"):
        WorkflowActivities()._factory_paused_fn(inp)
