"""A run with no plan goes from its spec's approval to the build, by its own record."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from temporalio.client import WorkflowHistory
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Replayer

from scf_workflow.temporal.payloads import GuardInputs, GuardInputsRequest
from scf_workflow.temporal.worker import feature_workflow_runner
from scf_workflow.temporal.workflows import FeatureWorkflow

pytestmark = pytest.mark.asyncio

SKIP = {"reason": "this task has no spec", "spec_approval_id": "a-1", "spec_approved_by": "user:u"}
READY = ("repo_target_set", "policy_loaded", "skill_profile_set", "knowledge_synced")
#: Recorded by the workflow as it was before the skip, on guard inputs that carry one: a
#: run whose plan gate was open when its worker was updated.
_PLAN_GATE_OPEN = Path(__file__).parent / "fixtures" / "feature_plan_gate_open.json"


def _guard(req: GuardInputsRequest) -> GuardInputs:
    return GuardInputs(
        plan_required=True,
        plan_skip=SKIP if req.phase == "plan" else None,
        preconditions=dict.fromkeys(READY, True),
    )


def _replayer() -> Replayer:
    return Replayer(
        workflows=[FeatureWorkflow],
        workflow_runner=feature_workflow_runner(),
        data_converter=pydantic_data_converter,
    )


async def test_the_skip_is_its_own_transition_and_never_an_approval(harness: Any) -> None:
    h = harness(guard_inputs_fn=_guard)
    async with h.worker():
        run = await h.start()
        await h.wait_awaiting(run, {"spec_approved_by_human"})
        await h.engine.atransition(run.id, "spec_approved_by_human")
        await h.wait_awaiting(run, {"review_approved_by_human"})  # it built with no plan gate
        history = await h.handle(run).fetch_history()

    [skipped] = [t for t in h.transitions(run) if t["from_state"] == "plan_review"]
    assert (skipped["event"], skipped["to_state"]) == ("plan_gate_skipped", "task_generation")
    assert (skipped["actor"], skipped["record"], skipped["payload"]) == ("system", None, SKIP)
    assert "plan_approved_by_human" not in [t["event"] for t in h.transitions(run)]
    await _replayer().replay_workflow(history)


async def test_a_run_already_at_its_plan_gate_replays() -> None:
    history = WorkflowHistory.from_json("wf-plan-gate-open", _PLAN_GATE_OPEN.read_text())

    await _replayer().replay_workflow(history)
