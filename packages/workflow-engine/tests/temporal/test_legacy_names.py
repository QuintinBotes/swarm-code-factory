"""The Temporal names from before the rename (``forge``), drained until 0.2.0.

New workflows start in the ``scf`` namespace on ``scf-feature`` under ``scf.*``
types; workflows started before the upgrade finish in the old namespace, under the
old type and activity names (the replay tests prove their histories still replay).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from temporalio import activity
from temporalio.testing import ActivityEnvironment

from scf_contracts.lines import canonical_service
from scf_workflow.temporal.activities import WorkflowActivities
from scf_workflow.temporal.config import TemporalSettings
from scf_workflow.temporal.engine import TemporalWorkflowEngine
from scf_workflow.temporal.payloads import ServiceStationInput, ServiceStationResult


def _settings(**env: str) -> TemporalSettings:
    return TemporalSettings(_env_file=None, **env)  # type: ignore[call-arg]


def test_a_new_install_uses_the_new_names_and_drains_the_old_ones() -> None:
    settings = _settings()
    assert (settings.temporal_namespace, settings.temporal_task_queue) == ("scf", "scf-feature")
    legacy = settings.legacy
    assert legacy is not None
    assert (legacy.temporal_namespace, legacy.temporal_task_queue) == ("forge", "forge-feature")
    assert legacy.temporal_host == settings.temporal_host


def test_an_empty_legacy_namespace_stops_the_drain() -> None:
    assert _settings(temporal_legacy_namespace="").legacy is None


def test_an_install_that_kept_the_old_names_has_nothing_to_drain() -> None:
    kept = _settings(temporal_namespace="forge", temporal_task_queue="forge-feature")
    assert kept.legacy is None


def test_legacy_activities_carry_the_old_names_and_call_the_same_body() -> None:
    acts = WorkflowActivities()
    current = [activity._Definition.must_from_callable(fn).name for fn in acts.register()]
    legacy = [activity._Definition.must_from_callable(fn).name for fn in acts.register(legacy=True)]
    assert all(name.startswith("scf.") for name in current)
    assert legacy == [name.replace("scf.", "forge.", 1) for name in current]


@pytest.mark.asyncio
async def test_a_service_station_scheduled_before_the_rename_runs_its_renamed_body() -> None:
    seen: list[str] = []

    def body(inp: ServiceStationInput) -> ServiceStationResult:
        seen.append(inp.name)
        return ServiceStationResult()

    acts = WorkflowActivities(service_bodies={"scf.open_pr": body})
    legacy = {
        activity._Definition.must_from_callable(fn).name: fn for fn in acts.register(legacy=True)
    }
    inp = ServiceStationInput(uuid.uuid4(), uuid.uuid4(), "forge.open_pr", "k")
    result = await ActivityEnvironment().run(legacy["forge.run_service_station"], inp)
    assert result.outcome == "succeeded"
    assert seen == ["scf.open_pr"]


def test_a_line_saved_before_the_rename_names_the_renamed_service() -> None:
    assert canonical_service("forge.open_pr") == "scf.open_pr"
    assert canonical_service("scf.open_pr") == "scf.open_pr"
    # Only catalog services are renamed; an unknown name is refused as it was.
    assert canonical_service("forge.nope") == "forge.nope"


class _Client:
    def __init__(self, namespace: str) -> None:
        self.namespace = namespace
        self.signalled: list[str] = []

    def get_workflow_handle(self, wf_id: str) -> Any:
        async def signal(*_a: object) -> None:
            self.signalled.append(wf_id)

        return SimpleNamespace(signal=signal)


def _engine(context: dict[str, Any], current: _Client, legacy: _Client) -> Any:
    async def legacy_factory() -> _Client:
        return legacy

    store = SimpleNamespace(get=lambda _id: SimpleNamespace(context=context))
    return TemporalWorkflowEngine(
        workspace_id=uuid.uuid4(),
        store=store,  # type: ignore[arg-type]
        client=current,  # type: ignore[arg-type]
        legacy_client_factory=legacy_factory,  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("context", "drained"),
    [
        ({"temporal_workflow_id": "wf-1"}, True),  # started before the rename
        ({"temporal_workflow_id": "wf-1", "temporal_namespace": "forge"}, True),
        ({"temporal_workflow_id": "wf-1", "temporal_namespace": "scf"}, False),
    ],
    ids=["no-namespace", "old-namespace", "new-namespace"],
)
async def test_a_run_is_signalled_in_the_namespace_its_workflow_lives_in(
    context: dict[str, Any], drained: bool
) -> None:
    current, legacy = _Client("scf"), _Client("forge")
    await _engine(context, current, legacy).astation_gate_changed(uuid.uuid4(), uuid.uuid4())
    assert (legacy if drained else current).signalled == ["wf-1"]
    assert not (current if drained else legacy).signalled
