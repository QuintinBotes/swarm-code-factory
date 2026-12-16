"""What the auto-approver would have decided at a run's gates (ADR-0021, #615).

The worker judges each ``spec``, ``plan`` and ``pr`` gate (``scf_worker.auto_approver``)
and records an opinion here, as an append-only audit entry. A pending gate
never shows it. Policy approvals have no user ID and cannot count as human decisions.
:func:`agreement` compares it with what people decided; one gate's newest opinion counts.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import datetime
from math import sqrt
from typing import Any

from pydantic import BaseModel, computed_field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from scf_contracts import RiskClass
from scf_contracts.audit import AuditEvent
from scf_db.audit.writer import SqlAuditWriter
from scf_db.models import ApprovalRequest, ApprovalStatus
from scf_db.models.audit import AuditLog
from scf_db.models.enums import ApprovalGate

__all__ = [
    "GATE_OPINION",
    "GateAgreement",
    "GateOpinion",
    "RepositoryAgreement",
    "agreement",
    "agreement_lower_bound",
    "pre_build_estimate",
    "record_opinion",
]

#: The audit action of one opinion; its target is the gate's approval request.
GATE_OPINION = "autonomy.gate_opinion"
#: The statuses that are a decision: an expired gate was not decided.
_DECIDED = (ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.CHANGES_REQUESTED)
#: The normal quantile of a 95% interval.
_Z = 1.96


class GateOpinion(BaseModel):
    """What the auto-approver would decide at one gate: to approve, unless it has reasons."""

    gate: str
    repository: str
    #: ``policy:<id>@<digest>``: the policy, at the version that judged.
    decider: str
    #: Why it would leave the gate to a person; empty when it would approve.
    reasons: list[str]
    #: The run's risk estimate from before the build, and the rules that gave it.
    estimated_class: RiskClass | None = None
    estimate_rules: list[str] = []
    #: The built change's class, at the ``pr`` gate.
    final_class: RiskClass | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def would_approve(self) -> bool:
        return not self.reasons

    @computed_field  # type: ignore[prop-decorator]
    @property
    def estimate_missed(self) -> bool | None:
        """The change came out riskier than estimated; ``None`` with nothing to compare."""
        if self.estimated_class is None or self.final_class is None:
            return None
        return self.final_class > self.estimated_class


class Disagreement(BaseModel):
    """A gate where the person decided otherwise. It does not name them."""

    approval_id: uuid.UUID
    workflow_run_id: uuid.UUID | None
    decision: ApprovalStatus
    decided_at: datetime | None
    would_approve: bool
    reasons: list[str]


class GateAgreement(BaseModel):
    gate: str
    decisions: int
    agreed: int
    agreement_rate: float
    #: With 95% confidence the true rate is above this.
    lower_bound: float
    disagreements: list[Disagreement]


class RepositoryAgreement(BaseModel):
    repository: str
    gates: list[GateAgreement]
    #: Built changes whose class was compared with the estimate, and how many were above it.
    estimates: int
    estimate_misses: int


def record_opinion(session: Session, request: ApprovalRequest, opinion: GateOpinion) -> None:
    """Append ``opinion`` on ``request`` to the audit log; the caller commits."""
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=request.workspace_id,
            action=GATE_OPINION,
            actor_type="system",
            target_type="approval",
            target_id=request.id,
            scope_type="workflow_run",
            scope_id=request.workflow_run_id,
            details=opinion.model_dump(mode="json"),
        )
    )


def pre_build_estimate(
    session: Session, workspace_id: uuid.UUID, run_id: uuid.UUID
) -> RiskClass | None:
    """The run's newest risk estimate, made at its ``spec`` or ``plan`` gate."""
    entries = session.scalars(
        select(AuditLog.details)
        .where(
            AuditLog.workspace_id == workspace_id,
            AuditLog.action == GATE_OPINION,
            AuditLog.scope_id == run_id,
        )
        .order_by(AuditLog.seq.desc())
    )
    opinions = (GateOpinion.model_validate(details) for details in entries)
    return next((o.estimated_class for o in opinions if o.estimated_class is not None), None)


def agreement_lower_bound(agreed: int, decisions: int) -> float:
    """The lower end of the 95% Wilson interval of ``agreed`` out of ``decisions``."""
    rate, spread = agreed / decisions, _Z**2 / decisions
    margin = _Z * sqrt(rate * (1 - rate) / decisions + spread / (4 * decisions))
    return max(0.0, (rate + spread / 2 - margin) / (1 + spread))


def agreement(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    since: datetime | None = None,
    repository: str | None = None,
    gate: str | None = None,
) -> list[RepositoryAgreement]:
    """Per repository and gate of the workspace, how often a person decided the same.

    ``since`` counts only opinions recorded from then on (#624's rolling window).
    """
    r = ApprovalRequest
    filters = [AuditLog.created_at >= since] if since is not None else []
    if gate is not None:
        filters.append(r.gate == ApprovalGate(gate))
    rows = session.execute(
        select(
            AuditLog.details,
            r.id,
            r.workflow_run_id,
            r.status,
            r.decided_by_id,
            r.decided_at,
            # A pr gate judged before its decision was judged before its checks had run.
            or_(r.gate != ApprovalGate.PR, AuditLog.created_at >= r.decided_at).label("final"),
        )
        .join(r, (r.id == AuditLog.target_id) & (r.workspace_id == AuditLog.workspace_id))
        .where(
            AuditLog.workspace_id == workspace_id,
            AuditLog.action == GATE_OPINION,
            *filters,
        )
        .order_by(AuditLog.seq)
    )
    newest = {row.id: (GateOpinion.model_validate(row.details), row) for row in rows}
    by_repository: defaultdict[str, list[tuple[GateOpinion, Any]]] = defaultdict(list)
    for opinion, row in newest.values():
        # Select the newest opinion before filtering, even if a run changed targets.
        if repository is None or opinion.repository.lower() == repository.lower():
            by_repository[repository or opinion.repository].append((opinion, row))
    report = []
    for name, judged in sorted(by_repository.items()):
        missed = [o.estimate_missed for o, _ in judged if o.estimate_missed is not None]
        decided: defaultdict[str, list[tuple[GateOpinion, Any]]] = defaultdict(list)
        for opinion, row in judged:
            if row.status in _DECIDED and row.decided_by_id is not None and row.final:
                decided[opinion.gate].append((opinion, row))
        report.append(
            RepositoryAgreement(
                repository=name,
                gates=[
                    _gate_agreement(gate, decided[gate])
                    for gate in ("spec", "plan", "pr")
                    if gate in decided
                ],
                estimates=len(missed),
                estimate_misses=sum(missed),
            )
        )
    return report


def _gate_agreement(gate: str, decided: list[tuple[GateOpinion, Any]]) -> GateAgreement:
    disagreements = [
        Disagreement(
            approval_id=row.id,
            workflow_run_id=row.workflow_run_id,
            decision=row.status,
            decided_at=row.decided_at,
            would_approve=opinion.would_approve,
            reasons=opinion.reasons,
        )
        for opinion, row in decided
        if opinion.would_approve != (row.status is ApprovalStatus.APPROVED)
    ]
    total, agreed = len(decided), len(decided) - len(disagreements)
    return GateAgreement(
        gate=gate,
        decisions=total,
        agreed=agreed,
        agreement_rate=agreed / total,
        lower_bound=agreement_lower_bound(agreed, total),
        disagreements=disagreements,
    )
