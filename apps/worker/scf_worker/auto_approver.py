"""The auto-approver, in shadow (ADR-0021, #615).

At a run's ``spec``, ``plan`` and ``pr`` gates it records what policy would decide and
why, beside the person's decision, which it never changes or waits for. A gate is judged
when it opens. A ``pr`` gate is judged again once a person has decided it: its checks
have not run when it opens. ``GET /autonomy/agreement`` compares the two.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services.auto_approver import (
    GATE_OPINION,
    GateOpinion,
    pre_build_estimate,
    record_opinion,
)
from scf_api.services.held_out import scenarios_for_run
from scf_api.services.run_gate_context import _kept_objective, _spec
from scf_api.services.workflow_gate_hook import WAITING_STATE_BY_GATE
from scf_approval.models import GateType
from scf_contracts import AgentObjective, DerivedRisk, RiskClass, RiskRules
from scf_contracts.autonomy import (
    POLICY_RISK_CLASSES,
    AutonomyPolicy,
    policy_decider,
    policy_may_approve,
)
from scf_contracts.run_context import PULL_REQUEST_KEY
from scf_db.base import in_workspace
from scf_db.models import ApprovalRequest, Task, WorkflowRun
from scf_db.models.audit import AuditLog
from scf_db.models.enums import ApprovalGate
from scf_db.models.held_out import SCENARIO_REJECTED
from scf_db.session import create_session_factory
from scf_policy.evaluator import first_match
from scf_risk import estimate
from scf_worker.celery_app import celery_app
from scf_worker.tasks.integration_queue import change_gaps, repository_rules
from scf_worker.temporal_services import commit_ci
from scf_workflow.temporal.activities import ApprovalFn
from scf_workflow.temporal.payloads import ApprovalInput

__all__ = ["JUDGE_TASK", "judge_decided_gates", "judge_gate", "with_shadow_opinion"]

logger = logging.getLogger(__name__)

JUDGE_TASK = "scf.autonomy.judge_decided_gates"
POLICY = AutonomyPolicy(id="auto-approver")
#: The longest that judging a gate may hold up its opening.
JUDGE_SECONDS = 10
#: How far back a decided gate is still judged.
JUDGE_WINDOW = timedelta(days=7)
#: The run-context key of the plan a ``plan`` gate shows (#727).
_PLAN_KEY = "plan"


def with_shadow_opinion(
    factory: sessionmaker[Session], create: ApprovalFn, *, timeout: float = JUDGE_SECONDS
) -> ApprovalFn:
    """``create``, then the auto-approver's opinion on the gate it opened.

    Best effort: a gate that cannot be judged opens as it would have.
    """

    async def open_and_judge(inp: ApprovalInput) -> uuid.UUID:
        opened = create(inp)
        approval_id = opened if isinstance(opened, uuid.UUID) else await opened
        try:
            judging = asyncio.to_thread(judge_gate, factory, inp.workspace_id, approval_id)
            await asyncio.wait_for(judging, timeout)
        except Exception:
            logger.exception("could not judge gate %s (non-fatal)", approval_id)
        return approval_id

    return open_and_judge


def judge_gate(
    factory: sessionmaker[Session], workspace_id: uuid.UUID, approval_id: uuid.UUID
) -> None:
    """Record what policy would decide at one gate. A run with no repository has no policy."""
    with factory() as session:
        request = in_workspace(session, ApprovalRequest, approval_id, workspace_id)
        if request is None or request.workflow_run_id is None:
            return
        run = in_workspace(session, WorkflowRun, request.workflow_run_id, workspace_id)
        task = in_workspace(session, Task, run.task_id, workspace_id) if run is not None else None
        if run is None or task is None:
            return
        target = AgentObjective(
            objective="auto-approver", repo_targets=task.repo_targets
        ).primary_repo_target
        if target is None:
            return
        gate = GateType(request.gate.value)
        rules = repository_rules(workspace_id, target.repo, target.base_branch)
        estimated: DerivedRisk | None = None
        final: RiskClass | None = None
        if gate is GateType.PR:
            final, reasons = _pr_gate(factory, session, run, target.repo, rules)
            estimated_class = pre_build_estimate(session, workspace_id, run.id)
            risk_class = final
        else:
            look = _spec_gate if gate is GateType.SPEC else _plan_gate
            paths, reasons = look(session, run, task)
            estimated = estimate(paths, rules) if rules is not None else None
            estimated_class = risk_class = estimated.risk_class if estimated else None
        if not policy_may_approve(WAITING_STATE_BY_GATE[gate], POLICY, risk_class):
            reasons.append(f"risk_class_{risk_class.value if risk_class else 'unknown'}")
        record_opinion(
            session,
            request,
            GateOpinion(
                gate=gate.value,
                repository=target.repo,
                decider=_decider(rules),
                reasons=reasons,
                estimated_class=estimated_class,
                estimate_rules=estimated.matched_rule_ids if estimated else [],
                final_class=final,
            ),
        )
        session.commit()


def _decider(rules: RiskRules | None) -> str:
    document = {
        "risk_classes": sorted(c.value for c in POLICY_RISK_CLASSES),
        "risk_rules": rules.model_dump(mode="json") if rules is not None else None,
    }
    return policy_decider(POLICY, document)


def _criteria(session: Session, run: WorkflowRun, task: Task) -> list[dict[str, Any]]:
    """The run's acceptance criteria; older tasks keep bare strings."""
    own = _kept_objective(run).get("acceptance_criteria") or task.acceptance_criteria
    if not own:
        spec = _spec(session, task)
        own = [c.model_dump() for c in spec.acceptance_criteria] if spec is not None else []
    return [c if isinstance(c, dict) else {"id": str(c)} for c in own]


def _spec_gate(session: Session, run: WorkflowRun, task: Task) -> tuple[list[str], list[str]]:
    """The globs the change is confined to, and why a person should read the spec."""
    criteria = _criteria(session, run, task)
    reasons = [] if criteria else ["no_acceptance_criteria"]
    reasons += [
        f"criterion_needs_a_person: {c.get('id')}" for c in criteria if c.get("kind") == "person"
    ]
    scenarios = scenarios_for_run(
        session, workspace_id=run.workspace_id, task_id=task.id, workflow_run_id=run.id
    )
    if all(s.state == SCENARIO_REJECTED for s in scenarios):
        reasons.append("no_held_out_scenarios")
    return list(task.allowed_paths), reasons


def _plan_gate(session: Session, run: WorkflowRun, task: Task) -> tuple[list[str], list[str]]:
    """The paths the change is expected in, and why a person should read the plan.

    A plan that predicts none is bounded by the task's ``allowed_paths``, which the
    diff's scope gate holds the change to.
    """
    allowed = list(task.allowed_paths)
    plan = run.context.get(_PLAN_KEY) or {}
    steps = [step for step in plan.get("steps") or [] if step.get("this_run", True)]
    if not steps:
        return allowed, ["no_plan"]
    criteria = [c.get("id") for c in _criteria(session, run, task)]
    planned = {cid for step in steps for cid in step.get("criteria") or []}
    reasons = [] if criteria else ["no_acceptance_criteria"]
    reasons += [f"criterion_not_planned: {cid}" for cid in criteria if cid not in planned]
    predicted = [str(path) for path in plan.get("predicted_paths") or []]
    if any(first_match(path, allowed) is None for path in predicted):
        reasons.append("plan_outside_allowed_paths")
    return predicted or allowed, reasons


def _pr_gate(
    factory: sessionmaker[Session],
    session: Session,
    run: WorkflowRun,
    repo: str,
    rules: RiskRules | None,
) -> tuple[RiskClass | None, list[str]]:
    """The change's final class, and why it is not eligible for automatic integration (#195)."""
    head = (run.context.get(PULL_REQUEST_KEY) or {}).get("head")
    if not head:
        return None, ["no_pull_request"]
    try:
        green, *_ = commit_ci(
            repo, head, workspace_id=run.workspace_id, run_id=run.id, session_factory=factory
        )
    except Exception:  # unreadable is not green, as at the merge guard
        logger.warning("CI could not be read for workflow run %s", run.id)
        green = False
    classification, missing = change_gaps(
        session, run.workspace_id, run, repo=repo, head=head, rules=rules, checks_green=green
    )
    final = RiskClass(classification.final_class) if classification is not None else None
    return final, [f"missing: {gap}" for gap in missing]


def judge_decided_gates(factory: sessionmaker[Session]) -> int:
    """Judge each recently decided gate that needs it; returns how many.

    That is a ``pr`` gate not judged since it was decided, and any gate never judged.
    """
    r = ApprovalRequest
    judged = select(AuditLog.id).where(
        AuditLog.workspace_id == r.workspace_id,
        AuditLog.action == GATE_OPINION,
        AuditLog.target_id == r.id,
        or_(r.gate != ApprovalGate.PR, AuditLog.created_at >= r.decided_at),
    )
    with factory() as session:
        waiting = session.execute(
            select(r.workspace_id, r.id).where(
                r.gate.in_((ApprovalGate.SPEC, ApprovalGate.PLAN, ApprovalGate.PR)),
                r.workflow_run_id.is_not(None),
                r.decided_by_id.is_not(None),
                r.decided_at >= datetime.now(UTC) - JUDGE_WINDOW,
                ~judged.exists(),
            )
        ).all()
    for workspace_id, approval_id in waiting:
        try:
            judge_gate(factory, workspace_id, approval_id)
        except Exception:
            logger.exception("could not judge gate %s", approval_id)
    return len(waiting)


@celery_app.task(name=JUDGE_TASK)
def judge_decided_gates_task() -> int:  # pragma: no cover - prod seam
    return judge_decided_gates(create_session_factory())
