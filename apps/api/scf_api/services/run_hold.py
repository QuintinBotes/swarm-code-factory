"""Why a governed run cannot start an agent yet, in words (#793).

The worker records on the run which of its preconditions are unmet, before each gate a
person decides and again while the run waits at ``task_ready``. Holding the run is right
(#272); this is how the gate, the inbox and the run's page say so.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_contracts import AgentRunResult
from scf_contracts.run_context import POLICY_HELD_KEY, PRECONDITIONS_UNMET_KEY
from scf_db.base import in_workspace
from scf_db.models import WorkflowRun
from scf_policy.loader import POLICY_RELATIVE_PATH
from scf_workflow.temporal.ids import agent_run_id

__all__ = ["held_because", "not_started", "workflow_of_first"]

_POLICY = POLICY_RELATIVE_PATH.as_posix()
#: What holds the run and what releases it, by the reason the worker records.
_POLICY_REASONS = {
    "no_checks_declared": (
        "The base branch declares no checks, so nothing could verify the change. "
        f"Add a {_POLICY} with at least one check command to the base branch."
    ),
    "policy_invalid": f"The base branch's {_POLICY} cannot be read. Correct it there.",
    "repository_not_connected": (
        "The task names no repository connected to this workspace. Connect it under "
        "Repositories, or set a connected one on the task."
    ),
    "repository_unavailable": (
        "SCF cannot read the task's repository. Check the repository's connection."
    ),
}
_PRECONDITION_REASONS = {
    "repo_target_set": _POLICY_REASONS["repository_not_connected"],
    "skill_profile_set": (
        "The task has none of the workspace's skill profiles. Set one on the task."
    ),
    "knowledge_synced": (
        "A knowledge source of the workspace has not synced yet. Wait for it, or sync it."
    ),
}


def held_because(context: dict[str, Any]) -> str | None:
    """What keeps the run from starting an agent and what releases it; ``None`` if nothing."""
    policy = context.get(POLICY_HELD_KEY)
    unmet = context.get(PRECONDITIONS_UNMET_KEY) or []
    # The policy's own reason says more than that it did not load.
    reasons = (
        [_POLICY_REASONS.get(policy, f"Its policy did not load ({policy}).")] if policy else []
    )
    reasons += [_PRECONDITION_REASONS[name] for name in unmet if name in _PRECONDITION_REASONS]
    if not reasons:
        return None
    return " ".join([*dict.fromkeys(reasons), "The run then continues by itself."])


def workflow_of_first(
    session: Session, *, workspace_id: uuid.UUID, run_id: uuid.UUID
) -> WorkflowRun | None:
    """The workflow run whose first agent run has the id ``run_id``."""
    # shortcut: the id is a hash of the workflow run's, so each is tried; store it on the
    # run when a workspace has too many runs to hash on a page load.
    ids = session.scalars(select(WorkflowRun.id).where(WorkflowRun.workspace_id == workspace_id))
    found = next((i for i in ids if agent_run_id(i) == run_id), None)
    return in_workspace(session, WorkflowRun, found, workspace_id) if found is not None else None


def not_started(
    session: Session, *, workspace_id: uuid.UUID, run_id: uuid.UUID
) -> AgentRunResult | None:
    """The pending result of a governed run's first agent run that has not started.

    Whoever starts a governed run is given that agent run's id, before it exists.
    """
    run = workflow_of_first(session, workspace_id=workspace_id, run_id=run_id)
    if run is None:
        return None
    held = held_because(run.context) if run.completed_at is None else None
    state = run.current_state.replace("_", " ")
    return AgentRunResult(
        run_id=run_id,
        task_id=run.task_id,
        needs_human=held is not None,
        # Where to follow the run until its agent starts (#724).
        artifacts={"workflow_run_id": str(run.id), "workflow_state": run.current_state},
        summary=" ".join(
            [f"No agent has started on this run: it is at {state}.", *([held] if held else [])]
        ),
    )
