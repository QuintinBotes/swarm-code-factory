"""Ask for a workspace to be deleted (#949); the worker's ``scf.workspace.delete`` does it."""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from scf_contracts.deployment import TERMINAL_STATES
from scf_db.models import AgentRun, Deployment, KnowledgeSyncRun, WorkflowRun
from scf_db.models.enums import RunStatus

__all__ = ["DELETE_TASK", "unfinished_work"]

DELETE_TASK = "scf.workspace.delete"

_RUNNING = (RunStatus.PENDING, RunStatus.RUNNING)


def unfinished_work(session: Session, workspace_id: uuid.UUID) -> dict[str, int]:
    """What still runs in the workspace, by kind: it would go on without its records."""
    unfinished = {
        # An escalated workflow run is still held by the workflow engine.
        "workflow_runs": (WorkflowRun, WorkflowRun.status.in_([*_RUNNING, RunStatus.ESCALATED])),
        "agent_runs": (AgentRun, AgentRun.status.in_(_RUNNING)),
        "knowledge_syncs": (KnowledgeSyncRun, KnowledgeSyncRun.status.in_(_RUNNING)),
        "deployments": (Deployment, Deployment.state.not_in(TERMINAL_STATES)),
    }
    counts = {
        kind: session.scalar(
            select(func.count())
            .select_from(model)
            .where(model.workspace_id == workspace_id, condition)
        )
        or 0
        for kind, (model, condition) in unfinished.items()
    }
    return {kind: count for kind, count in counts.items() if count}
