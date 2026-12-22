"""Build the Temporal worker that runs the workflows + their Activities (F25).

The worker registers ``scf.FeatureWorkflow``, the line interpreter
``scf.StationWorkflow`` (spec K §4.2) and every bound Activity from a
:class:`WorkflowActivities` instance on the configured task queue. Until 0.2.0 a
worker can also register them under their names before the rename (``forge.*``),
to run the workflows started then to completion.
``apps/worker/scf_worker/temporal_main.py`` is the process entrypoint.

The workflow sandbox is configured to **pass through** SCF's own packages (and
pydantic/cryptography) so importing the workflow module never re-executes the
heavier ``scf_workflow.temporal`` package body (which pulls in the Rust
``cryptography`` binding) inside the deterministic sandbox. Our workflow code is
deterministic by construction; Temporal still enforces determinism at runtime.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from temporalio.client import Client
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import (
    SandboxedWorkflowRunner,
    SandboxRestrictions,
)

from scf_workflow.temporal.activities import WorkflowActivities
from scf_workflow.temporal.config import DEFAULT_TASK_QUEUE
from scf_workflow.temporal.station_workflow import LegacyStationWorkflow, StationWorkflow
from scf_workflow.temporal.workflows import FeatureWorkflow, LegacyFeatureWorkflow

#: Modules safe to import directly inside the workflow sandbox (our deterministic
#: code + its serialization deps).
_PASSTHROUGH = (
    "scf_workflow",
    "scf_contracts",
    "pydantic",
    "pydantic_core",
    "cryptography",
    "yaml",
)


def feature_workflow_runner() -> SandboxedWorkflowRunner:
    """The sandbox runner used by both the worker and the replay test."""
    return SandboxedWorkflowRunner(
        restrictions=SandboxRestrictions.default.with_passthrough_modules(*_PASSTHROUGH)
    )


def build_temporal_worker(
    client: Client,
    activities: WorkflowActivities,
    *,
    task_queue: str = DEFAULT_TASK_QUEUE,
    current: bool = True,
    legacy: bool = False,
) -> Worker:
    """Construct a :class:`temporalio.worker.Worker` for the feature and station workflows.

    ``current`` registers the ``scf.*`` types, ``legacy`` the ``forge.*`` ones of
    workflows started before the rename (until 0.2.0); at least one is needed.
    """
    if not (current or legacy):
        raise ValueError("a worker registers the current types, the legacy ones, or both")
    workflows: list[type] = []
    registered: list[Callable[..., Awaitable[object]]] = []
    if current:
        workflows += [FeatureWorkflow, StationWorkflow]
        registered += activities.register()
    if legacy:
        workflows += [LegacyFeatureWorkflow, LegacyStationWorkflow]
        registered += activities.register(legacy=True)
    return Worker(
        client,
        task_queue=task_queue,
        workflows=workflows,
        activities=registered,
        workflow_runner=feature_workflow_runner(),
    )


__all__ = ["build_temporal_worker", "feature_workflow_runner"]
