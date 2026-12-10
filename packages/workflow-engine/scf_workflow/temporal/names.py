"""Temporal type names: ``scf.*``, and the ``forge.*`` names from before the rename.

Workflows started before the rename have the type ``forge.FeatureWorkflow`` or
``forge.StationWorkflow``, and their histories name ``forge.*`` activities. Replaying
one must schedule the same activity types, so a workflow takes its activities'
prefix from its own type. The worker that drains the old namespace registers the
``forge.*`` names until 0.2.0 (``scf_worker.temporal_main``).
"""

from __future__ import annotations

from temporalio import workflow

PREFIX = "scf"
LEGACY_PREFIX = "forge"


def activity_name(name: str) -> str:
    """The type of activity ``name`` for the running workflow: ``scf.<name>``, or
    ``forge.<name>`` in a workflow started before the rename."""
    legacy = workflow.info().workflow_type.startswith(f"{LEGACY_PREFIX}.")
    return f"{LEGACY_PREFIX if legacy else PREFIX}.{name}"


def legacy_name(name: str) -> str:
    """``scf.<x>`` -> ``forge.<x>``: the name a type had before the rename."""
    return f"{LEGACY_PREFIX}.{name.removeprefix(f'{PREFIX}.')}"


__all__ = ["LEGACY_PREFIX", "PREFIX", "activity_name", "legacy_name"]
