"""The plan a governed run's plan gate asks a person to approve (#727).

Worked out from the task's spec as last saved: the spec's requirements as ordered steps,
which of them this run does, and the design decisions the spec records. It is kept on the
run when the gate opens, and the gate's request names it by hash, so an approval's audit
entry says which plan was approved. A task with no spec has nothing to work one out from:
the run and the request then say that no plan was written, and why.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_api.services.spec_version_service import list_versions
from scf_contracts import SpecManifest
from scf_contracts.run_context import PLAN_KEY
from scf_db.base import in_workspace
from scf_db.models import ApprovalRequest, ApprovalStatus, Task, WorkflowRun
from scf_db.models.enums import ApprovalGate
from scf_spec import generate_tasks

__all__ = ["PlanChanged", "approved_plan", "generate_plan", "record_plan"]


class PlanChanged(Exception):
    """The run no longer holds the plan a person approved."""


def generate_plan(session: Session, task: Task) -> dict[str, Any]:
    """The plan for ``task``, or ``{"missing": why}`` when there is nothing to plan from."""
    if task.spec_id is None:
        return {"missing": "SCF works a plan out from a spec, and this task has none."}
    versions = list_versions(session, workspace_id=task.workspace_id, spec_id=task.spec_id)
    try:
        manifest = SpecManifest.model_validate(versions[0].manifest) if versions else None
    except ValidationError:  # saved under older rules: no reason for the gate not to open
        return {"missing": "SCF works a plan out from a spec, and this task's cannot be read."}
    if manifest is None or not manifest.requirements:
        return {"missing": "SCF works a plan out from a spec, and this task's has no requirements."}
    steps = generate_tasks(manifest)
    keys = {step.id: step.key for step in steps}
    # A task made from one requirement does that step; any other task does them all.
    one_step = task.key in keys.values()
    plan: dict[str, Any] = {
        "spec": manifest.id,
        "spec_version": versions[0].version_number,
        "steps": [
            {
                "key": step.key,
                "text": requirement.text,
                "criteria": [c.id for c in step.acceptance_criteria],
                "after": [keys[task_id] for task_id in step.depends_on],
                "this_run": not one_step or step.key == task.key,
            }
            for requirement, step in zip(manifest.requirements, steps, strict=True)
        ],
        # `spec plan` writes a placeholder to be filled in, which decides nothing.
        "decisions": [
            {"id": d.id, "title": d.title, "status": d.status, "decision": d.decision}
            for d in manifest.decisions
            if d.decision and not d.decision.startswith("TODO:")
        ],
    }
    return {**plan, "sha256": _sha256(plan)}


def _sha256(plan: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()


def approved_plan(session: Session, run: WorkflowRun) -> dict[str, Any]:
    """The plan a person approved for ``run``, or ``{"missing": why}`` when there is none (#821).

    A version of the spec saved since changes nothing: the plan is kept on the run. Raises
    :class:`PlanChanged` when what the run holds is not what the approval named by hash.
    """
    payload = session.scalar(
        select(ApprovalRequest.payload)
        .where(
            ApprovalRequest.workspace_id == run.workspace_id,
            ApprovalRequest.workflow_run_id == run.id,
            ApprovalRequest.gate == ApprovalGate.PLAN,
            ApprovalRequest.status == ApprovalStatus.APPROVED,
        )
        .order_by(ApprovalRequest.decided_at.desc())
        .limit(1)
    )
    approved = ((payload or {}).get("plan") or {}).get("sha256")
    plan = run.context.get(PLAN_KEY) or {}
    if approved is None:
        return {"missing": plan.get("missing") or "No person approved one."}
    if _sha256({k: v for k, v in plan.items() if k != "sha256"}) != approved:
        raise PlanChanged("the run's plan is not the one a person approved; start a new run")
    return {**plan, "sha256": approved}


def record_plan(
    session: Session, *, workspace_id: uuid.UUID, workflow_run_id: uuid.UUID
) -> dict[str, Any]:
    """Write the run's plan onto it; return what names that plan on the gate's request.

    The caller commits.
    """
    run = in_workspace(session, WorkflowRun, workflow_run_id, workspace_id)
    task = in_workspace(session, Task, run.task_id, workspace_id) if run is not None else None
    if run is None or task is None:
        return {"sha256": None}
    plan = generate_plan(session, task)
    run.context = {**run.context, PLAN_KEY: plan}
    return {name: plan.get(name) for name in ("sha256", "spec", "spec_version")}
