"""A run whose repository lacks what it needs is refused before any spend (#609)."""

from __future__ import annotations

from typing import Any

import pytest

from scf_contracts import WorkflowState
from scf_workflow.temporal.payloads import GuardInputs, GuardInputsRequest

pytestmark = pytest.mark.asyncio

GAPS = [
    {"code": "no_tests_command", "detail": "the policy declares no tests_command"},
    {"code": "reviewer_not_configured", "detail": "no reviewer model is configured"},
]


async def test_a_run_with_gaps_is_refused_with_the_list_and_spends_nothing(harness: Any) -> None:
    phases: list[str] = []
    spent: list[str] = []

    def guard(req: GuardInputsRequest) -> GuardInputs:
        phases.append(req.phase)
        return GuardInputs(gaps=GAPS)

    def spend(inp: Any) -> Any:
        spent.append(type(inp).__name__)
        raise AssertionError("a refused run must not reach this")

    h = harness(guard_inputs_fn=guard, red_team_fn=spend, run_agent_fn=spend)
    async with h.worker():
        run = await h.start()
        result = await h.handle(run).result()

    assert (result.final_state, result.failure_reason) == (
        WorkflowState.FAILED,
        "admission_refused",
    )
    assert (phases, spent) == (["admission"], [])
    [refusal] = h.transitions(run)
    assert (refusal["from_state"], refusal["to_state"]) == ("created", "failed")
    assert refusal["payload"]["gaps"] == GAPS


async def test_a_run_with_no_gap_goes_on(harness: Any) -> None:
    h = harness(guard_inputs_fn=lambda _: GuardInputs())
    async with h.worker():
        run = await h.start()
        await h.wait_awaiting(run, {"spec_approved_by_human", "spec_changes_requested"})
        assert h.engine.get_run(run.id).current_state == "spec_review"
        await h.handle(run).signal("cancel_run", "test over")
