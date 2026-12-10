"""What people did on each landed change, and how long its run waited for them (#611).

Read from where each act is already recorded; ``docs/metrics/factory-metrics.md``
lists the sources. Nothing here names a person.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from scf_obs.analytics.lead_time import _covered

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

__all__ = ["HumanEvidence", "human_evidence"]

GATE = "gate_decision"
RESUME = "resume"
DEPLOY = "deploy_decision"

Interval = tuple[datetime, datetime]


@dataclass(frozen=True)
class HumanEvidence:
    #: One kind per act.
    touches: tuple[str, ...]
    #: ``None`` when a pause in the run was recorded without its time.
    person_wait_seconds: float | None
    started_at: datetime
    repository: str


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _resumes(context: dict[str, Any]) -> list[Interval | None]:
    """Each resume by a person: from the pause before it, ``None`` when not timed."""
    found: list[Interval | None] = []
    paused_at: object = None
    for step in context.get("transitions") or []:
        at = step.get("at")
        if step.get("event") == RESUME and str(step.get("actor")).startswith("user:"):
            found.append(
                (datetime.fromisoformat(paused_at), datetime.fromisoformat(at))
                if isinstance(paused_at, str) and isinstance(at, str)
                else None
            )
        paused_at = at
    return found


def human_evidence(
    session: Session, workspace_id: UUID, run_ids: Collection[UUID]
) -> dict[UUID, HumanEvidence]:
    """The evidence for each change among ``run_ids``, by its attempt's run id."""
    from sqlalchemy import func, or_, select

    from scf_db.models import (
        AgentRun,
        ApprovalDecision,
        ApprovalRequest,
        ChangeOutcome,
        RunIntervention,
        SubAgentRun,
        WorkflowRun,
    )
    from scf_db.models.deployment import Deployment, DeploymentApproval, DeploymentTransition

    changes = [
        (change, run, flow)
        for change, run, flow in session.execute(
            select(ChangeOutcome, AgentRun, WorkflowRun)
            .join(AgentRun, AgentRun.id == ChangeOutcome.agent_run_id)
            .outerjoin(WorkflowRun, WorkflowRun.id == AgentRun.workflow_run_id)
            .where(
                ChangeOutcome.workspace_id == workspace_id,
                ChangeOutcome.agent_run_id.in_(run_ids),
            )
        )
    ]
    if not changes:
        return {}
    # A governed change's acts may be on any of its workflow run's agent runs, and an
    # agent run's on its sub-agent runs: every one leads back to the change's attempt.
    flows: dict[UUID | None, list[UUID]] = defaultdict(list)
    for _, run, flow in changes:
        if flow is not None:
            flows[flow.id].append(run.id)
    runs: dict[UUID | None, list[UUID]] = {run.id: [run.id] for _, run, _ in changes}
    for run_id, flow_id in session.execute(
        select(AgentRun.id, AgentRun.workflow_run_id).where(
            AgentRun.workflow_run_id.in_(list(flows))
        )
    ):
        runs[run_id] = flows[flow_id]
    parents = list(runs)
    while parents:
        children = {
            child: runs[parent]
            for child, parent in session.execute(
                select(SubAgentRun.agent_run_id, SubAgentRun.parent_agent_run_id).where(
                    SubAgentRun.workspace_id == workspace_id,
                    SubAgentRun.parent_agent_run_id.in_(parents),
                    SubAgentRun.agent_run_id.is_not(None),
                )
            )
            if child not in runs
        }
        runs.update(children)
        parents = list(children)

    touches: dict[UUID, list[str]] = defaultdict(list)
    waits: dict[UUID, list[Interval]] = defaultdict(list)
    untimed: set[UUID] = set()

    for run_id, kind in session.execute(
        select(RunIntervention.agent_run_id, RunIntervention.kind).where(
            RunIntervention.workspace_id == workspace_id,
            RunIntervention.agent_run_id.in_(list(runs)),
        )
    ):
        for target in runs[run_id]:
            touches[target].append(kind)

    gates = session.scalars(
        select(ApprovalRequest).where(
            ApprovalRequest.workspace_id == workspace_id,
            or_(
                ApprovalRequest.agent_run_id.in_(list(runs)),
                ApprovalRequest.workflow_run_id.in_(list(flows)),
            ),
        )
    ).all()
    votes = dict(
        session.execute(
            select(ApprovalDecision.approval_request_id, func.count())
            .where(ApprovalDecision.approval_request_id.in_([gate.id for gate in gates]))
            .group_by(ApprovalDecision.approval_request_id)
        ).all()
    )
    for gate in gates:
        acts = votes.get(gate.id, 0) or int(gate.decided_by_id is not None)
        for target in runs.get(gate.agent_run_id) or flows.get(gate.workflow_run_id) or []:
            touches[target] += [GATE] * acts
            if gate.decided_at is not None:
                waits[target].append((gate.created_at, gate.decided_at))

    for _, run, flow in changes:
        for pause in _resumes(flow.context) if flow is not None else []:
            touches[run.id].append(RESUME)
            if pause is None:
                untimed.add(run.id)
            else:
                waits[run.id].append(pause)

    merged: dict[str | None, list[UUID]] = defaultdict(list)
    for change, run, _ in changes:
        if change.merge_commit_sha:
            merged[change.merge_commit_sha].append(run.id)
    deployments: dict[UUID, list[UUID]] = {
        deployment.id: (
            runs.get(deployment.agent_run_id)
            or flows.get(deployment.workflow_run_id)
            or merged[deployment.commit_sha]
        )
        for deployment in session.scalars(
            select(Deployment).where(
                Deployment.workspace_id == workspace_id,
                or_(
                    Deployment.agent_run_id.in_(list(runs)),
                    Deployment.workflow_run_id.in_(list(flows)),
                    Deployment.commit_sha.in_(list(merged)),
                ),
            )
        )
    }
    approvals = select(DeploymentApproval.deployment_id).where(
        DeploymentApproval.deployment_id.in_(list(deployments))
    )
    # A rejection is recorded only as the transition it made.
    rejections = select(DeploymentTransition.deployment_id).where(
        DeploymentTransition.deployment_id.in_(list(deployments)),
        DeploymentTransition.event == "reject",
        DeploymentTransition.actor.startswith("user:"),
    )
    for decision in (*session.scalars(approvals), *session.scalars(rejections)):
        for target in deployments[decision]:
            touches[target].append(DEPLOY)

    found = {}
    for change, run, flow in changes:
        started = _utc((flow or run).created_at)
        found[run.id] = HumanEvidence(
            touches=tuple(touches[run.id]),
            person_wait_seconds=(
                None
                if run.id in untimed
                else _covered(waits[run.id], started, _utc(change.outcome_at))
            ),
            started_at=started,
            repository=change.repo_full_name,
        )
    return found
