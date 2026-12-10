"""A run whose change is integrated outside its pr gate completes by itself (#614)."""

from __future__ import annotations

from typing import Any

import pytest

from scf_contracts import WorkflowState
from scf_workflow.temporal.payloads import ChangeIntegrated, WithdrawGateInput

pytestmark = pytest.mark.asyncio

BY_POLICY = ChangeIntegrated(
    "integrated_by_policy", details={"pull_request": 7, "commit": "merge-7"}
)


async def _to_the_pr_gate(h: Any) -> Any:
    run = await h.start()
    await h.wait_awaiting(run, {"spec_approved_by_human"})
    await h.engine.atransition(run.id, "spec_approved_by_human")
    await h.wait_awaiting(run, {"review_approved_by_human"})
    return run


async def test_a_waiting_run_is_merged_and_closed_and_its_gate_withdrawn(harness: Any) -> None:
    withdrawn: list[WithdrawGateInput] = []

    def withdraw(inp: WithdrawGateInput) -> int:
        withdrawn.append(inp)
        return 1

    h = harness(withdraw_gate_fn=withdraw)
    async with h.worker():
        run = await _to_the_pr_gate(h)
        assert await h.engine.achange_integrated(run.id, BY_POLICY) is True
        result = await h.handle(run).result()
        # A redelivery finds a finished workflow, and that is no error.
        assert await h.engine.achange_integrated(run.id, BY_POLICY) is False

    assert result.final_state == WorkflowState.CLOSED
    assert h.state_path(run)[-2:] == [
        ("awaiting_review", "merged", "change_integrated"),
        ("merged", "closed", "close_task"),
    ]
    merged = h.transitions(run)[-2]
    assert merged["actor"] == "system"
    assert merged["payload"] == {
        "reason": "integrated_by_policy",
        "pull_request": 7,
        "commit": "merge-7",
    }
    [inp] = withdrawn
    assert (inp.workflow_run_id, inp.workspace_id) == (run.id, h.workspace_id)
    assert (inp.gate, inp.reason) == ("pr", "integrated_by_policy")


async def test_the_person_who_merged_is_the_one_recorded(harness: Any) -> None:
    h = harness()
    async with h.worker():
        run = await _to_the_pr_gate(h)
        await h.engine.achange_integrated(
            run.id, ChangeIntegrated("integrated_by_person", "github:dev")
        )
        await h.handle(run).result()

    merged = h.transitions(run)[-2]
    assert merged["to_state"] == "merged"
    assert (merged["actor"], merged["payload"]) == (
        "github:dev",
        {"reason": "integrated_by_person"},
    )


async def test_word_that_comes_before_the_gate_waits_for_it(harness: Any) -> None:
    """Nothing is skipped: an early signal neither passes nor answers another gate."""
    h = harness()
    async with h.worker():
        run = await h.start()
        await h.wait_awaiting(run, {"spec_approved_by_human"})
        await h.engine.achange_integrated(run.id, BY_POLICY)
        assert h.engine.get_run(run.id).current_state == "spec_review"
        await h.engine.atransition(run.id, "spec_approved_by_human")
        result = await h.handle(run).result()

    assert result.final_state == WorkflowState.CLOSED
    assert ("awaiting_review", "merged", "change_integrated") in h.state_path(run)
