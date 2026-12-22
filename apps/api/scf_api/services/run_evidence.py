"""A governed run's five trust marks in one shape (#619).

Every mark is about one commit, the head of the run's newest builder attempt that
recorded one, and is read from where its station recorded it. What was not recorded
for that commit reads ``unknown``, never a pass (ADR-0007).
"""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_agent.providers.family import UnknownModelFamily, provider_family
from scf_api.services.attestation_service import attestation_for
from scf_contracts import AgentObjective, RiskClass
from scf_contracts.run_context import (
    CHECKS_KEY,
    CRITERIA_KEY,
    CRITERION_PROOF_CHECK,
    INDEPENDENT_REVIEW_CHECK,
    MERGE_GUARD_KEY,
    RED_TEAM_CHECK,
    REVIEWS_KEY,
)
from scf_db.models import AgentRun, Task, WorkflowRun
from scf_db.models.red_team import VERDICT_BLOCKED, VERDICT_NOT_RUN, VERDICT_SURVIVED
from scf_db.redteam import RedTeamRepository
from scf_db.risk_repository import RiskRepository
from scf_obs.analytics.factory import PRIMARY_ROLE

__all__ = ["RunEvidence", "run_evidence"]

UNKNOWN = "unknown"
#: Checks that are a mark of their own, so the checks mark leaves them out.
_OWN_MARK = frozenset({CRITERION_PROOF_CHECK, INDEPENDENT_REVIEW_CHECK, RED_TEAM_CHECK})


class CriteriaMark(BaseModel):
    """``proven`` when every criterion is, ``unproven`` when one is not, or ``unknown``."""

    verdict: str = UNKNOWN
    proven: int | None = None
    #: The criteria the proof covered, else those the task declares.
    total: int | None = None


class CheckEvidence(BaseModel):
    name: str
    passed: bool


class ChecksMark(BaseModel):
    """``passed`` when every check SCF ran did, ``failed``, or ``unknown`` before any ran."""

    verdict: str = UNKNOWN
    passed: int | None = None
    total: int | None = None
    checks: list[CheckEvidence] = []
    #: What the merge guard last read of CI: ``passed``, ``failed``, ``pending``,
    #: ``no_check_runs``, ``unreadable`` or ``unknown``.
    ci: str = UNKNOWN


class ReviewMark(BaseModel):
    """``approve``, ``request_changes``, ``not_run`` when none could be made, or ``unknown``."""

    verdict: str = UNKNOWN
    reason: str | None = None
    builder_family: str = UNKNOWN
    reviewer_family: str = UNKNOWN


class RedTeamMark(BaseModel):
    """``survived``, ``blocked``, ``not_run`` with its reason, or ``unknown``."""

    verdict: str = UNKNOWN
    reason: str | None = None


class RiskMark(BaseModel):
    """The class the change ships as and what decided it, or ``unknown``."""

    risk_class: str = UNKNOWN
    #: ``rule:<id>`` per matched policy rule, ``default`` when none matched,
    #: ``fallback`` when the diff could not be read, ``override`` when a person set it.
    reasons: list[str] = []


class RunEvidence(BaseModel):
    workflow_run_id: uuid.UUID
    #: The title of the run's task.
    title: str
    #: The run's newest builder attempt, whose trace shows its steps; ``None`` before one.
    agent_run_id: uuid.UUID | None
    #: The commit the marks are about; ``None`` before the run has made one.
    head_commit: str | None
    criteria: CriteriaMark
    checks: ChecksMark
    review: ReviewMark
    red_team: RedTeamMark
    risk: RiskMark
    #: The newest attestation naming the commit, if it was attested.
    attestation_id: uuid.UUID | None


def _family(model: object) -> str:
    try:
        return provider_family(str(model or "")).value
    except UnknownModelFamily:
        return UNKNOWN


def _criteria(attempt: dict[str, Any], declared: int) -> CriteriaMark:
    recorded = attempt.get(CRITERIA_KEY)
    if not recorded:
        return CriteriaMark(total=declared)
    proven = sum(c.get("verdict") == "proven" for c in recorded)
    total = len(recorded)
    return CriteriaMark(
        verdict="proven" if proven == total else "unproven", proven=proven, total=total
    )


def _checks(attempt: dict[str, Any], guard: dict[str, Any]) -> ChecksMark:
    ci = UNKNOWN
    if guard:
        reason = str(guard.get("ci_reason") or UNKNOWN).partition(":")[0].removeprefix("ci_")
        ci = "passed" if guard.get("ci_status_green") else reason
    if not attempt:
        return ChecksMark(ci=ci)
    checks = [
        CheckEvidence(name=str(c.get("id")), passed=c.get("passed") is True)
        for c in attempt.get("checks", [])
        # A check recorded since #394 names its source; the builder's word is not one.
        if c.get("id") not in _OWN_MARK and c.get("source", "gate") in ("gate", "model")
    ]
    passed = sum(c.passed for c in checks)
    return ChecksMark(
        verdict="passed" if checks and passed == len(checks) else "failed",
        passed=passed,
        total=len(checks),
        checks=checks,
        ci=ci,
    )


def _review(review: dict[str, Any], builder_model: str | None) -> ReviewMark:
    reason: str | None
    if review.get("refused"):
        verdict, reason = "not_run", str(review["refused"])
    else:
        verdict = review.get("verdict") or UNKNOWN
        reason = review.get("reason") or ("diff_truncated" if review.get("truncated") else None)
    return ReviewMark(
        verdict=verdict,
        reason=reason,
        builder_family=_family(review.get("builder_model") or builder_model),
        reviewer_family=_family(review.get("reviewer_model")),
    )


def _red_team(session: Session, run: WorkflowRun, head: str | None) -> RedTeamMark:
    for scan in RedTeamRepository(session).get_by_run(run.workspace_id, run.id):
        # Before the run has a commit, the scan before the spec gate is all there is.
        if scan.evidence.get("head_commit") != head:
            continue
        if scan.verdict == VERDICT_NOT_RUN:
            return RedTeamMark(
                verdict=VERDICT_NOT_RUN, reason=str(scan.evidence.get("reason") or UNKNOWN)
            )
        if scan.verdict == VERDICT_BLOCKED:
            return RedTeamMark(verdict=VERDICT_BLOCKED, reason=scan.kind)
        if scan.verdict == VERDICT_SURVIVED and head is not None:
            return RedTeamMark(verdict=VERDICT_SURVIVED)
        return RedTeamMark()
    return RedTeamMark()


def _risk(session: Session, run: WorkflowRun, head: str | None) -> RiskMark:
    if head is None:
        return RiskMark()
    rows = RiskRepository(session).list_classifications(
        run.workspace_id, commit_sha=head, workflow_run_id=run.id, limit=1
    )
    if not rows:
        return RiskMark()
    row = rows[0]
    reasons = [f"rule:{rule}" for rule in row.matched_rule_ids]
    if row.fallback_applied:
        reasons.append("fallback")
    # Only a named override ships a change below its derived class (spec A §3.1).
    named = bool((row.override_approver or "").strip() and (row.override_reason or "").strip())
    ships_as = row.final_class if named else max(row.derived_class, row.final_class)
    if named:
        reasons.append("override")
    return RiskMark(risk_class=RiskClass(ships_as).value, reasons=reasons or ["default"])


def run_evidence(
    session: Session, *, workspace_id: uuid.UUID, run_id: uuid.UUID
) -> RunEvidence | None:
    """The run's trust marks; ``None`` when the workspace has no such run."""
    run = session.get(WorkflowRun, run_id)
    if run is None or run.workspace_id != workspace_id:
        return None
    task = session.get(Task, run.task_id)
    assert task is not None  # workflow_run.task_id is a non-null foreign key
    builders = session.scalars(
        select(AgentRun)
        .where(AgentRun.workflow_run_id == run.id, AgentRun.role == PRIMARY_ROLE)
        .order_by(AgentRun.created_at.desc())
    ).all()
    heads = [
        (str(head), builder.model)
        for builder in builders
        if (head := ((builder.output or {}).get("artifacts") or {}).get("head_commit"))
    ]
    head, builder_model = heads[0] if heads else (None, None)
    attempts = [a for a in run.context.get(CHECKS_KEY) or [] if a.get("head_commit") == head]
    attempt: dict[str, Any] = max(attempts, key=lambda a: a.get("attempt", 0), default={})
    review: dict[str, Any] = next(
        (
            r
            for r in run.context.get(REVIEWS_KEY) or []
            if attempt
            and r.get("attempt") == attempt.get("attempt")
            and r.get("repository") == attempt.get("repository")
        ),
        {},
    )
    guard = run.context.get(MERGE_GUARD_KEY) or {}
    target = AgentObjective(
        objective=task.title, repo_targets=task.repo_targets
    ).primary_repo_target
    attestation = (
        attestation_for(session, workspace_id, run.id, repository=target.repo, head_commit=head)
        if head is not None and target is not None
        else None
    )
    return RunEvidence(
        workflow_run_id=run.id,
        title=task.title,
        agent_run_id=builders[0].id if builders else None,
        head_commit=head,
        criteria=_criteria(attempt, len(task.acceptance_criteria or [])),
        checks=_checks(attempt, guard if head and guard.get("head_commit") == head else {}),
        review=_review(review, builder_model),
        red_team=_red_team(session, run, head),
        risk=_risk(session, run, head),
        attestation_id=attestation.id if attestation is not None else None,
    )
