"""Frozen ``FeatureWorkflow`` replay (spec K P2, step 0).

``fixtures/feature_happy_path.json`` is a happy-path history recorded with the
time-skipping harness *before* the P2 seams landed. Replaying it with today's
``FeatureWorkflow`` proves the payload additions and engine changes kept the
workflow's command order (and old payloads still decode). The canary proves a
command-order change is caught.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from temporalio import workflow
from temporalio.client import WorkflowHistory
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Replayer

from scf_workflow.temporal.names import LEGACY_PREFIX, PREFIX
from scf_workflow.temporal.payloads import WorkflowParams, WorkflowResult
from scf_workflow.temporal.worker import feature_workflow_runner
from scf_workflow.temporal.workflows import FeatureWorkflow, LegacyFeatureWorkflow

pytestmark = pytest.mark.asyncio

_FIXTURES = Path(__file__).parent / "fixtures"
_FIXTURE = _FIXTURES / "feature_happy_path.json"
#: A cancel recorded while ``cancel_run`` took only a reason (the actor came later).
_CANCEL = _FIXTURES / "feature_cancel_signal.json"
#: One spec-changes round recorded before #288 drafted again on it (no redraft step).
_SPEC_CHANGES = _FIXTURES / "feature_spec_changes.json"


def _load(path: Path, workflow_id: str, *, renamed: bool = False) -> WorkflowHistory:
    """A fixture, recorded under the ``forge.*`` names before the rename.

    ``renamed`` swaps in the ``scf.*`` names, standing for a run started after it.
    """
    text = path.read_text()
    return WorkflowHistory.from_json(
        workflow_id, text.replace(f'"{LEGACY_PREFIX}.', f'"{PREFIX}.') if renamed else text
    )


def _history(*, renamed: bool = False) -> WorkflowHistory:
    return _load(_FIXTURE, "wf-frozen-feature-happy-path", renamed=renamed)


def _replayer() -> Replayer:
    return Replayer(
        workflows=[FeatureWorkflow, LegacyFeatureWorkflow],
        workflow_runner=feature_workflow_runner(),
        data_converter=pydantic_data_converter,
    )


#: Each history replays under the names it was recorded with (a run started before the
#: rename, drained by the legacy worker) and under the new ones.
renamed = pytest.mark.parametrize("renamed", [False, True], ids=["forge-names", "scf-names"])


@renamed
async def test_frozen_feature_happy_path_replays(renamed: bool) -> None:
    await _replayer().replay_workflow(_history(renamed=renamed))


@renamed
async def test_a_one_argument_cancel_history_replays(renamed: bool) -> None:
    history = _load(_CANCEL, "wf-frozen-feature-cancel", renamed=renamed)
    await _replayer().replay_workflow(history)


@renamed
async def test_a_spec_changes_round_from_before_the_redraft_replays(renamed: bool) -> None:
    """The ``held-out-redraft-288`` patch keeps this history's command order."""
    history = _load(_SPEC_CHANGES, "wf-frozen-feature-spec-changes", renamed=renamed)
    await _replayer().replay_workflow(history)


@workflow.defn(name="scf.FeatureWorkflow")
class _ReorderedWorkflow:
    """Same name, one activity before the first persist: a command-order change."""

    @workflow.run
    async def run(self, params: WorkflowParams) -> WorkflowResult:  # pragma: no cover
        from datetime import timedelta

        from scf_contracts import WorkflowState

        await workflow.execute_activity(
            "scf.pause_and_notify", arg=None, start_to_close_timeout=timedelta(seconds=5)
        )
        return WorkflowResult(final_state=WorkflowState.CREATED, transition_count=0)

    @workflow.update
    async def submit_event(self, event: Any) -> str:  # pragma: no cover
        return "created"

    @workflow.signal
    async def cancel_run(self, reason: str = "cancelled") -> None:  # pragma: no cover
        return None


async def test_frozen_replay_catches_a_command_order_change() -> None:
    replayer = Replayer(
        workflows=[_ReorderedWorkflow],
        workflow_runner=feature_workflow_runner(),
        data_converter=pydantic_data_converter,
    )
    with pytest.raises(workflow.NondeterminismError):
        await replayer.replay_workflow(_history(renamed=True))
