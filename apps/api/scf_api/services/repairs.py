"""Repair evidence and progression, serialized on the landed change (#629).

The item lives on the original outcome, including when a repair itself fails.
Dispatch owns run creation. Its persisted delivery ids are also the receipt
for each phase, so a crash after a start cannot spend the attempt twice.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.orm import Session

from scf_api.services.deploy_providers import provider_resolver
from scf_contracts.automation import IntakeSource
from scf_contracts.exception_reasons import ExceptionReason
from scf_db.models import AgentRun, ChangeOutcome, ChangeVerdict, Incident, Task, WorkflowRun
from scf_db.models.deployment import Deployment, Environment
from scf_db.models.enums import DeploymentKind, DeploymentState, RunStatus
from scf_db.models.factory_metrics import CHANGE_CLOSED, CHANGE_LANDED
from scf_deploy.errors import ProviderNotConfiguredError
from scf_integrations.github import GitHubClient


class RepairProposal(BaseModel):
    original_change_id: uuid.UUID
    repository: str
    pr_number: int
    merge_commit_sha: str | None
    phase: Literal["revert", "forward"]

    @property
    def delivery_id(self) -> str:
        return f"scf:intake:{uuid.uuid5(self.original_change_id, self.phase)}"

    @property
    def reference(self) -> str:
        return f"{self.repository}#{self.pr_number}"

    @property
    def objective(self) -> str:
        if self.phase == "revert":
            return f"Revert {self.reference}"
        return f"Fix the failure introduced by {self.reference}"

    @property
    def pr_line(self) -> str:
        verb = "Reverts" if self.phase == "revert" else "Repairs"
        return f"{verb} {self.reference}"


def proposal_for(run: AgentRun | WorkflowRun) -> RepairProposal | None:
    if isinstance(run, WorkflowRun):
        context = run.context.get("trigger")
    else:
        context = run.inputs.get("context")
    intake = (context or {}).get("intake") or {}
    if intake.get("source") != IntakeSource.REPAIR or not intake.get("repair"):
        return None
    proposal = RepairProposal.model_validate(intake["repair"])
    return proposal if proposal.delivery_id == intake.get("id") else None


def original_change_id(session: Session, run: AgentRun | WorkflowRun) -> uuid.UUID | None:
    if isinstance(run, AgentRun) and run.workflow_run_id:
        workflow = session.get(WorkflowRun, run.workflow_run_id)
        if workflow is None or workflow.workspace_id != run.workspace_id:
            return None
        run = workflow
    proposal = proposal_for(run)
    return proposal.original_change_id if proposal else None


def _deployment_match() -> ColumnElement[bool]:
    return and_(
        Deployment.workspace_id == ChangeOutcome.workspace_id,
        Deployment.kind != DeploymentKind.ROLLBACK,
        or_(
            Deployment.agent_run_id == ChangeOutcome.agent_run_id,
            Deployment.commit_sha == ChangeOutcome.merge_commit_sha,
        ),
    )


def _can_restore(session: Session, change: ChangeOutcome) -> bool:
    configs = session.execute(
        select(Deployment.repo_id, Environment.provider_config)
        .select_from(ChangeOutcome)
        .join(Deployment, _deployment_match())
        .join(Environment, Environment.id == Deployment.environment_id)
        .where(
            ChangeOutcome.id == change.id,
            Environment.workspace_id == change.workspace_id,
            Deployment.state.in_([DeploymentState.SUCCEEDED, DeploymentState.ROLLED_BACK]),
        )
    )
    resolve = provider_resolver(change.workspace_id)
    for repo, config in configs:
        if GitHubClient.owner_repo(repo).lower() != change.repo_full_name.lower():
            continue
        try:
            if resolve(config).supports_native_rollback():
                return True
        except ProviderNotConfiguredError:
            continue
    return False


def _attach(session: Session, change: ChangeOutcome, evidence: dict[str, Any]) -> None:
    if change.repair_item and evidence in change.repair_item["evidence"]:
        return
    # A failed repair belongs to its original item. Never repair a repair recursively.
    root = session.scalar(
        select(ChangeOutcome)
        .where(
            ChangeOutcome.workspace_id == change.workspace_id,
            ChangeOutcome.id == (change.original_change_id or change.id),
            ChangeOutcome.outcome == CHANGE_LANDED,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if root is None:
        return
    item = dict(root.repair_item or {})
    if not item:
        revert = not root.reverted_at and _can_restore(session, root)
        item = {"phase": "revert" if revert else "forward", "evidence": []}
    if change.original_change_id:
        evidence["repair_change_id"] = str(change.id)
        if item["phase"] == "landed" and item.get("fixed_by") == str(change.id):
            # A later incident can invalidate a previously landed fix.
            item["phase"] = "forward"
    if evidence not in item["evidence"]:
        root.repair_item = {**item, "evidence": [*item["evidence"], evidence]}
        session.flush()


def attach_incident(session: Session, incident: Incident) -> None:
    if not incident.deployment_id:
        return
    changes = session.execute(
        select(ChangeOutcome, Deployment.repo_id)
        .join(Deployment, _deployment_match())
        .where(
            ChangeOutcome.workspace_id == incident.workspace_id,
            ChangeOutcome.outcome == CHANGE_LANDED,
            Deployment.id == incident.deployment_id,
            Deployment.project_id == incident.project_id,
        )
        .order_by(ChangeOutcome.id)
    )
    for change, repo in changes:
        if GitHubClient.owner_repo(repo).lower() != change.repo_full_name.lower():
            continue
        _attach(
            session,
            change,
            {
                "incident_id": str(incident.id),
                "deployment_id": str(incident.deployment_id),
                "failure": incident.title,
                "impact": incident.impact_summary or incident.description,
            },
        )


def collect_failures(session: Session, workspace_id: uuid.UUID) -> None:
    """Also pick up existing verdicts, inferred links and out-of-order deliveries."""
    for change, verdict in session.execute(
        select(ChangeOutcome, ChangeVerdict)
        .join(ChangeVerdict, ChangeVerdict.change_outcome_id == ChangeOutcome.id)
        .where(
            ChangeOutcome.workspace_id == workspace_id,
            ChangeOutcome.outcome == CHANGE_LANDED,
            ChangeVerdict.workspace_id == workspace_id,
            ChangeVerdict.verdict == "failed",
        )
        .order_by(ChangeOutcome.id)
    ):
        _attach(
            session,
            change,
            {
                "verdict_id": str(verdict.id),
                "failure": verdict.evidence,
            },
        )
    for incident in session.scalars(
        select(Incident).where(
            Incident.workspace_id == workspace_id, Incident.deployment_id.is_not(None)
        )
    ):
        attach_incident(session, incident)


def _root_run(
    session: Session, change: ChangeOutcome, delivery: str
) -> AgentRun | WorkflowRun | None:
    workflow = session.scalar(
        select(WorkflowRun).where(
            WorkflowRun.workspace_id == change.workspace_id,
            WorkflowRun.context[("trigger", "intake", "id")].as_string() == delivery,
        )
    )
    return workflow or session.scalar(
        select(AgentRun).where(
            AgentRun.workspace_id == change.workspace_id,
            AgentRun.workflow_run_id.is_(None),
            AgentRun.inputs[("context", "intake", "id")].as_string() == delivery,
        )
    )


def _escalate(run: AgentRun | WorkflowRun) -> None:
    reason = ExceptionReason.REPAIR_LIMIT.value
    if isinstance(run, WorkflowRun):
        steps = run.context.get("transitions") or []
        run.context = {
            **run.context,
            "last_event": reason,
            "transitions": [
                *steps,
                {
                    "sequence": len(steps) + 1,
                    "event": reason,
                    "from_state": run.current_state,
                    "to_state": "failed",
                    "actor": "system",
                    "at": datetime.now(UTC).isoformat(),
                    "idempotency_key": f"{run.id}:{reason}",
                    "payload": {"reason": reason},
                },
            ],
        }
        run.current_state = "failed"
    else:
        output = run.output or {}
        run.output = {**output, "repair_failure": output.get("error"), "error": reason}
    run.status = RunStatus.FAILED


def reconcile(session: Session, workspace_id: uuid.UUID) -> set[uuid.UUID]:
    """Advance settled attempts and identify tasks needing repair intake."""
    candidates: set[uuid.UUID] = set()
    for change, task_id in session.execute(
        select(ChangeOutcome, AgentRun.task_id)
        .join(AgentRun, AgentRun.id == ChangeOutcome.agent_run_id)
        .where(
            AgentRun.workspace_id == workspace_id,
            ChangeOutcome.workspace_id == workspace_id,
            ChangeOutcome.repair_item["phase"].as_string().in_(["revert", "forward"]),
        )
        .order_by(ChangeOutcome.id)
        .with_for_update(of=ChangeOutcome)
    ):
        if task_id is not None:
            candidates.add(task_id)
        item = change.repair_item
        assert item is not None
        proposal = _proposal(change)
        run = _root_run(session, change, proposal.delivery_id)
        if run is not None:
            item = {**item, f"{proposal.phase}_run_id": str(run.id)}
            change.repair_item = item
        if run and run.status in (RunStatus.PENDING, RunStatus.RUNNING):
            continue
        if proposal.phase == "revert" and change.reverted_at:
            change.repair_item = {**item, "phase": "forward"}
            continue
        if run is None:
            continue
        child = session.scalar(
            select(ChangeOutcome)
            .join(AgentRun, AgentRun.id == ChangeOutcome.agent_run_id)
            .where(
                ChangeOutcome.workspace_id == workspace_id,
                ChangeOutcome.original_change_id == change.id,
                AgentRun.workspace_id == workspace_id,
                AgentRun.workflow_run_id == run.id
                if isinstance(run, WorkflowRun)
                else AgentRun.id == run.id,
            )
        )
        failed = run.status in (RunStatus.FAILED, RunStatus.ESCALATED, RunStatus.CANCELLED)
        if child:
            failed |= child.outcome == CHANGE_CLOSED or any(
                e.get("repair_change_id") == str(child.id) for e in item["evidence"]
            )
        if proposal.phase == "revert":
            if failed or (child and child.outcome == CHANGE_LANDED):
                change.repair_item = {**item, "phase": "forward"}
        elif failed:
            _escalate(run)
            change.repair_item = {**item, "phase": ExceptionReason.REPAIR_LIMIT.value}
        elif child and child.outcome == CHANGE_LANDED:
            change.repair_item = {**item, "phase": "landed", "fixed_by": str(child.id)}

    return candidates


def _proposal(change: ChangeOutcome) -> RepairProposal:
    assert change.repair_item is not None
    return RepairProposal(
        original_change_id=change.id,
        repository=change.repo_full_name,
        pr_number=change.pr_number,
        merge_commit_sha=change.merge_commit_sha,
        phase=change.repair_item["phase"],
    )


def pending(session: Session, task: Task) -> tuple[RepairProposal, str] | None:
    changes = session.scalars(
        select(ChangeOutcome)
        .join(AgentRun, AgentRun.id == ChangeOutcome.agent_run_id)
        .where(
            ChangeOutcome.workspace_id == task.workspace_id,
            AgentRun.workspace_id == task.workspace_id,
            AgentRun.task_id == task.id,
            ChangeOutcome.repair_item["phase"].as_string().in_(["revert", "forward"]),
        )
        .order_by(ChangeOutcome.outcome_at, ChangeOutcome.id)
    )
    for change in changes:
        proposal = _proposal(change)
        if proposal.phase == "revert" and change.reverted_at:
            continue  # Another PR restored it while this proposal was queued.
        assert change.repair_item is not None
        if change.repair_item.get(f"{proposal.phase}_run_id"):
            continue
        if not _root_run(session, change, proposal.delivery_id):
            return proposal, json.dumps(change.repair_item["evidence"], ensure_ascii=False)[:4000]
    return None
