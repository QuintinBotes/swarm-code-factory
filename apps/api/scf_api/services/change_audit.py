"""Sample delivered changes for a person's audit and measure each gate against it (#403).

A run is selected when it is marked ready for a person (its ``pr`` gate opens), so
the sample cannot depend on later outcomes: deterministically, by a hash of its id
against the workspace's ``audit_sample_rate`` (0.1 by default), and always when a
shadow-mode gate would have blocked it (#194). The selection is stored only in
``change_audit``, which no agent-facing surface reads, and records what each gate
decided at that moment.

A person with write access records one verdict per criterion and whether they would
accept the change. The report counts, per gate, the audited changes it judged, its
false accepts (it passed and the person found a criterion ``not_met`` or would not
accept) and its false rejects (it failed earlier on the run and the person accepted
the change with no criterion ``not_met``). It never names who audited.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_api.deps import Principal
from scf_api.schemas.change_audit import AuditVerdictIn, GateAccuracy
from scf_contracts.run_context import CHECKS_KEY, HELD_OUT_CHECK, INDEPENDENT_REVIEW_CHECK
from scf_db.models import RiskClassification, RiskGateObservation, WorkflowRun, Workspace
from scf_db.models.change_audit import AUDIT_SAMPLED, AUDIT_SHADOW_BLOCK, ChangeAudit

__all__ = [
    "AUDITED_GATES",
    "DEFAULT_SAMPLE_RATE",
    "AuditNotFound",
    "VerdictRefused",
    "gate_outcomes",
    "gate_report",
    "in_audit_sample",
    "list_audits",
    "record_verdict",
    "report",
    "sample_rate",
    "select_for_audit",
    "set_sample_rate",
]

#: The gates measured, by the check id each records on a run's check attempts.
AUDITED_GATES = (
    "criterion_proof",
    "criterion_audit",
    INDEPENDENT_REVIEW_CHECK,
    "red_team",
    HELD_OUT_CHECK,
)
DEFAULT_SAMPLE_RATE = 0.1
_SETTING = "audit_sample_rate"


class AuditNotFound(LookupError):
    """No such selected change in the caller's workspace."""


class VerdictRefused(ValueError):
    """The verdict does not judge exactly the change's criteria."""


def in_audit_sample(run_id: uuid.UUID, rate: float) -> bool:
    """Whether ``run_id`` falls in a ``rate`` sample: the same answer every time."""
    digest = hashlib.sha256(run_id.bytes).digest()
    return int.from_bytes(digest[:8]) / 2**64 < rate


def gate_outcomes(context: Mapping[str, Any]) -> dict[str, dict[str, bool]]:
    """Each audited gate that ran: whether it passed last, and whether it failed before."""
    attempts = sorted(context.get(CHECKS_KEY, []), key=lambda a: a.get("attempt", 0))
    seen: dict[str, list[bool]] = {}
    for attempt in attempts:
        for check in attempt.get("checks", []):
            if check.get("id") in AUDITED_GATES:
                seen.setdefault(check["id"], []).append(bool(check.get("passed")))
    return {
        gate: {"passed": runs[-1], "failed_before": not all(runs[:-1])}
        for gate, runs in seen.items()
    }


def gate_report(rows: Iterable[ChangeAudit]) -> dict[str, GateAccuracy]:
    """Per gate, how often it was wrong on the audited ``rows``: a pure function."""
    counts = {
        gate: {"audited": 0, "false_accepts": 0, "false_rejects": 0} for gate in AUDITED_GATES
    }
    for row in rows:
        if row.would_accept is None:
            continue  # not audited yet
        rejected = not row.would_accept or "not_met" in row.verdicts.values()
        for gate, outcome in row.gates.items():
            if gate not in counts:
                continue
            counts[gate]["audited"] += 1
            counts[gate]["false_accepts"] += outcome.get("passed") is True and rejected
            counts[gate]["false_rejects"] += outcome.get("failed_before") is True and not rejected
    # shortcut: #228's outcome verdict does not exist yet; count its ``failed`` here once it does.
    return {
        gate: GateAccuracy(
            audited=c["audited"],
            false_accepts=c["false_accepts"],
            false_rejects=c["false_rejects"],
            failed_outcomes="unmeasured",
        )
        for gate, c in counts.items()
    }


def sample_rate(session: Session, workspace_id: uuid.UUID) -> float:
    workspace = session.get(Workspace, workspace_id)
    settings = workspace.settings if workspace is not None else {}
    return float(settings.get(_SETTING, DEFAULT_SAMPLE_RATE))


def set_sample_rate(session: Session, workspace_id: uuid.UUID, rate: float) -> None:
    workspace = session.get(Workspace, workspace_id)
    assert workspace is not None  # the caller's own workspace
    workspace.settings = {**workspace.settings, _SETTING: rate}


def _shadow_would_block(session: Session, run: WorkflowRun) -> bool:
    """A shadow-mode gate's risk decision disagreed with what it let through (#194)."""
    found = session.scalar(
        select(RiskGateObservation.id)
        .join(RiskClassification, RiskGateObservation.classification_id == RiskClassification.id)
        .where(
            RiskClassification.workflow_run_id == run.id,
            RiskClassification.workspace_id == run.workspace_id,
            RiskClassification.enforcement_mode == "shadow",
            RiskGateObservation.agreed.is_(False),
        )
        .limit(1)
    )
    return found is not None


def select_for_audit(
    session: Session, run: WorkflowRun, criteria: Iterable[str]
) -> ChangeAudit | None:
    """Select ``run`` for audit if it falls in the sample; once per run (#403).

    Called when the run is marked ready for a person; ``criteria`` are the ids the
    person judges. A run already selected keeps its row.
    """
    existing = session.scalar(select(ChangeAudit).where(ChangeAudit.workflow_run_id == run.id))
    if existing is not None:
        return existing
    if _shadow_would_block(session, run):
        reason = AUDIT_SHADOW_BLOCK
    elif in_audit_sample(run.id, sample_rate(session, run.workspace_id)):
        reason = AUDIT_SAMPLED
    else:
        return None
    row = ChangeAudit(
        workspace_id=run.workspace_id,
        workflow_run_id=run.id,
        reason=reason,
        criteria=list(criteria),
        gates=gate_outcomes(run.context),
    )
    session.add(row)
    session.flush()
    return row


def list_audits(session: Session, principal: Principal, *, pending: bool) -> list[ChangeAudit]:
    query = select(ChangeAudit).where(ChangeAudit.workspace_id == principal.workspace_id)
    if pending:
        query = query.where(ChangeAudit.would_accept.is_(None))
    return list(session.scalars(query.order_by(ChangeAudit.created_at)))


def record_verdict(
    session: Session, principal: Principal, audit_id: uuid.UUID, body: AuditVerdictIn
) -> ChangeAudit:
    """Record the person's verdict, replacing an earlier one of theirs or anyone's."""
    row = session.get(ChangeAudit, audit_id)
    if row is None or row.workspace_id != principal.workspace_id:
        raise AuditNotFound(str(audit_id))
    if set(body.verdicts) != set(row.criteria):
        raise VerdictRefused("give one verdict for each of the change's criteria, and no other")
    row.verdicts = dict(body.verdicts)
    row.would_accept = body.would_accept
    row.note = body.note
    row.audited_by = principal.user_id
    row.audited_at = datetime.now(UTC)
    session.flush()
    return row


def report(
    session: Session, principal: Principal, *, since: datetime, until: datetime
) -> dict[str, GateAccuracy]:
    rows = session.scalars(
        select(ChangeAudit).where(
            ChangeAudit.workspace_id == principal.workspace_id,
            ChangeAudit.created_at >= since,
            ChangeAudit.created_at < until,
        )
    )
    return gate_report(rows)
