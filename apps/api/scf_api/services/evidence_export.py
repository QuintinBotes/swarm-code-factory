"""One completed run's evidence as a Software Factory Specification v0.1 bundle (#218).

The bundle holds only what SCF recorded for the run: an item with no record behind it is
left out, never filled in, and a stored attestation is copied, not signed again. Text a
person, an agent or a model wrote (descriptions, notes, findings, command output, tool
arguments) stays out; the work item it came from is named by a digest.
"""

from __future__ import annotations

import base64
import hashlib
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_api import __version__
from scf_api.observability.redaction import redact_text
from scf_api.services.attestation_service import _names_commit, _signed_predicate, work_item_of
from scf_contracts import AgentObjective
from scf_contracts.attestation import CHANGE_PROVENANCE_PREDICATE_TYPE, SCF_AGENT
from scf_contracts.audit import canonical_json
from scf_contracts.run_context import CHECKS_KEY, CRITERIA_KEY, MERGE_GUARD_KEY, REVIEWS_KEY
from scf_db.attest.repository import AttestationRepository
from scf_db.models import (
    AgentRun,
    ApprovalDecision,
    ApprovalRequest,
    AuditLog,
    Task,
    User,
    WorkflowRun,
)
from scf_db.models.enums import ApprovalGate, ApprovalStatus, UserRole
from scf_obs.analytics.factory import PRIMARY_ROLE

__all__ = ["CLAIMED_LEVEL", "SPEC_VERSION", "EvidenceUnavailable", "export_evidence"]

SPEC_VERSION = "0.1"
#: What a bundle claims when it holds the specification's statement (#1068), signed when
#: the change was attested. Any other bundle claims ``traceable``: see ``_claim``.
CLAIMED_LEVEL = "attested"

_DECISIONS = {
    "approve": "approved",
    "reject": "rejected",
    "request_changes": "changes_requested",
}


class EvidenceUnavailable(ValueError):
    """The run's record cannot make a bundle; the message says what is missing."""


def _sha256(data: bytes) -> dict[str, str]:
    return {"sha256": hashlib.sha256(data).hexdigest()}


def _iso(at: datetime) -> str:
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


def _agent(model: str) -> dict[str, str]:
    # One agent name for every role: two identities differ only when the models do.
    return {"identity": f"{SCF_AGENT}:{model}", "kind": "agent", "model": model}


def _check_results(run: WorkflowRun, attempt: dict[str, Any], head: str) -> dict[str, Any] | None:
    checks: list[dict[str, Any]] = []
    for c in attempt.get("checks") or []:
        if not c.get("source"):
            continue  # recorded before #394, which did not say who produced it
        entry = {
            "id": str(c["id"]),
            # A flaky check has no outcome of its own here: it counted as it was judged.
            "outcome": "passed" if c.get("passed") else "failed",
            "source": c["source"],
            "revision": head,
        }
        if c.get("command_sha256"):
            entry["command_digest"] = {"sha256": c["command_sha256"]}
        checks.append(entry)
    guard = run.context.get(MERGE_GUARD_KEY) or {}
    if guard.get("head_commit") == head:
        checks += [
            {
                "id": str(c.get("name")),
                "outcome": c["outcome"],
                "source": "ci",
                "revision": head,
                "conclusion": c.get("conclusion"),
            }
            for c in guard.get("ci_checks") or []
        ]
    return {"checks": checks} if checks else None


def _criterion_proof(attempt: dict[str, Any], base: str, head: str) -> dict[str, Any] | None:
    recorded = attempt.get(CRITERIA_KEY)
    if not recorded:
        return None
    criteria = []
    for c in recorded:
        entry = {k: c.get(k) for k in ("id", "kind", "before", "after", "verdict", "reason")}
        # A ``check`` criterion's proof records the check's name in place of a test.
        named = c["tests"] if c["kind"] == "check" else []
        entry["tests"] = [] if named else c["tests"]
        if named:
            entry["check"] = named[0]
        criteria.append(entry)
    proof: dict[str, Any] = {"base_revision": base, "head_revision": head, "criteria": criteria}
    audits = [(c["id"], c["audit"]) for c in recorded if c.get("audit")]
    models = {audit.get("model") for _, audit in audits}
    if len(models) == 1 and (model := models.pop()):
        proof["audit"] = {
            "auditor": _agent(model),
            "results": [
                {"id": cid, "verdict": "passed" if a.get("would_still_pass") == "no" else "failed"}
                for cid, a in audits
            ],
        }
    return proof


def _review_verdict(run: WorkflowRun, attempt: dict[str, Any], head: str) -> dict[str, Any] | None:
    for review in run.context.get(REVIEWS_KEY) or []:
        if (
            attempt
            and review.get("attempt") == attempt.get("attempt")
            and review.get("repository") == attempt.get("repository")  # one of several (#381)
            and review.get("verdict")
            and review.get("reviewer_model")
            and not review.get("refused")
            and not review.get("truncated")  # it did not see the whole change
        ):
            return {
                "revision": head,
                "reviewer": _agent(review["reviewer_model"]),
                "verdict": review["verdict"],
            }
    return None


def _credential_scope(
    session: Session, run: WorkflowRun, agent_run_ids: list[uuid.UUID]
) -> dict[str, Any] | None:
    issued = session.scalars(
        select(AuditLog)
        .where(
            AuditLog.workspace_id == run.workspace_id,
            AuditLog.action == "github.token_issued",
            AuditLog.details["run_id"].as_string().in_([str(i) for i in (run.id, *agent_run_ids)]),
        )
        .order_by(AuditLog.seq)
    )
    credentials = [
        {
            "repository": row.details["repository"],
            "permissions": row.details["permissions"],
            "issued_at": _iso(row.created_at),
            "expires_at": row.details["expires_at"],
        }
        for row in issued
    ]
    return {"credentials": credentials} if credentials else None


def _decision_record(session: Session, run: WorkflowRun) -> dict[str, Any] | None:
    """Who decided the run's pull request gate; ``None`` when nothing says who did."""
    decisions = []
    people = False
    votes = session.execute(
        select(ApprovalDecision, User.role)
        .join(ApprovalRequest, ApprovalRequest.id == ApprovalDecision.approval_request_id)
        .join(User, User.id == ApprovalDecision.approver_user_id)
        .where(
            ApprovalRequest.workflow_run_id == run.id,
            ApprovalRequest.workspace_id == run.workspace_id,
            ApprovalRequest.gate == ApprovalGate.PR,
        )
    )
    for vote, role in votes:
        person = role != UserRole.AGENT_RUNNER
        people = people or person
        decider = {
            "identity": f"user:{vote.approver_user_id}",
            "kind": "person" if person else "agent",
        }
        decisions.append((vote.created_at, decider, _DECISIONS[vote.decision]))
    by_policy = session.scalars(
        select(ApprovalRequest).where(
            ApprovalRequest.workflow_run_id == run.id,
            ApprovalRequest.workspace_id == run.workspace_id,
            ApprovalRequest.gate == ApprovalGate.PR,
            ApprovalRequest.status == ApprovalStatus.APPROVED,
            ApprovalRequest.decided_by_id.is_(None),
            ApprovalRequest.decided_at.is_not(None),
        )
    )
    for request in by_policy:
        if policy := request.payload.get("policy_decider"):
            assert request.decided_at is not None  # the query asks for it
            decider = {"identity": policy, "kind": "agent"}
            decisions.append((request.decided_at, decider, "approved"))
    if not decisions:
        return None
    if not people:  # the format lists decisions only beside a person's
        return {"human_decisions": False, "decisions": []}
    return {
        "human_decisions": True,
        "decisions": sorted(
            (
                {
                    "subject": "change",
                    "decider": decider,
                    "decision": decision,
                    "decided_at": _iso(at),
                }
                for at, decider, decision in decisions
            ),
            key=canonical_json,
        ),
    }


def _claim(predicates: list[Mapping[str, Any]], recorded: dict[str, Any]) -> str:
    """``attested`` when every signed predicate says what the bundle records and names a
    builder's model (ATT-05, ATT-06), else ``traceable``."""
    supported = predicates and all(
        all(p.get(k) == v for k, v in recorded.items()) and any(b["model"] for b in p["builders"])
        for p in predicates
    )
    return CLAIMED_LEVEL if supported else "traceable"


def export_evidence(
    session: Session, *, workspace_id: uuid.UUID, run_id: uuid.UUID
) -> dict[str, bytes] | None:
    """The bundle's files by path; ``None`` when the workspace has no such run.

    Raises :class:`EvidenceUnavailable` when the run is not finished, when it recorded
    no change or no work item, or when an item would hold a secret-shaped value.
    """
    run = session.get(WorkflowRun, run_id)
    if run is None or run.workspace_id != workspace_id:
        return None
    if run.completed_at is None:
        raise EvidenceUnavailable("the run has not completed")
    task = session.get(Task, run.task_id)
    assert task is not None  # workflow_run.task_id is a non-null foreign key
    agent_runs = session.scalars(
        select(AgentRun)
        .where(AgentRun.workflow_run_id == run.id)
        .order_by(AgentRun.created_at.desc(), AgentRun.id.desc())
    ).all()
    # The change is the newest builder attempt's that recorded one, as for run_evidence.
    built = [
        (r, artifacts)
        for r in agent_runs
        if r.role == PRIMARY_ROLE
        and (artifacts := (r.output or {}).get("artifacts") or {}).get("head_commit")
    ]
    target = AgentObjective(
        objective=task.title, repo_targets=task.repo_targets
    ).primary_repo_target
    if not built or target is None or not built[0][1].get("base_commit"):
        raise EvidenceUnavailable("the run recorded no change (repository, base and head commit)")
    builder, artifacts = built[0]
    base, head = str(artifacts["base_commit"]), str(artifacts["head_commit"])
    work_item = work_item_of(workspace_id, task, builder)
    if work_item is None:
        raise EvidenceUnavailable("the run did not record the work item it read")
    criteria = builder.inputs.get("acceptance_criteria") or []
    change = {"repository": target.repo, "base_revision": base, "head_revision": head}
    attempts = [a for a in run.context.get(CHECKS_KEY) or [] if a.get("head_commit") == head]
    attempt: dict[str, Any] = max(attempts, key=lambda a: a.get("attempt", 0), default={})
    items: list[tuple[str, str, dict[str, Any] | None]] = [
        (
            "run-record",
            "run-record",
            {
                "run_id": str(run.id),
                "work_item": work_item,
                "change": change,
                "criteria": list(dict.fromkeys(str(c["id"]) for c in criteria)),
                "started_at": _iso(run.started_at or run.created_at),
                "finished_at": _iso(run.completed_at),
            },
        ),
        ("check-results", "check-results", _check_results(run, attempt, head)),
        ("criterion-proof", "criterion-proof", _criterion_proof(attempt, base, head)),
        ("review-verdict", "review-verdict", _review_verdict(run, attempt, head)),
        (
            "credential-scope",
            "credential-scope",
            _credential_scope(session, run, [r.id for r in agent_runs]),
        ),
        ("decision-record", "decision-record", _decision_record(session, run)),
    ]
    attested = [
        row
        for row in AttestationRepository(session).list(workspace_id, workflow_run_id=run.id)
        if _names_commit(row, target.repo, head)
    ]
    # The format holds no other statement type than its own (ATT-02). A run attested
    # before SCF signed one keeps SCF's own statement in its bundle.
    published = [r for r in attested if r.predicate_type == CHANGE_PROVENANCE_PREDICATE_TYPE]
    items += [
        ("attestation", f"attestation-{row.id}", row.envelope) for row in published or attested
    ]

    files: dict[str, bytes] = {}
    evidence = []
    for kind, name, body in items:
        if body is None:
            continue
        text = canonical_json(body)
        readable = text
        if kind == "attestation":
            readable += base64.b64decode(body["payload"]).decode()
        if redact_text(readable) != readable:
            raise EvidenceUnavailable(f"the {kind} item holds a value shaped like a secret")
        path = f"evidence/{name}.json"
        files[path] = text.encode()
        evidence.append({"type": kind, "path": path, "digest": _sha256(files[path])})
    manifest = {
        "spec_version": SPEC_VERSION,
        "claimed_level": _claim(
            [_signed_predicate(r) for r in published],
            {"work_item": work_item, **change, "run_id": str(run.id)},
        ),
        "factory": {"name": "Swarm Code Factory", "version": __version__},
        "work_item": work_item,
        "change": change,
        "evidence": sorted(evidence, key=lambda e: str(e["path"])),
    }
    files["manifest.json"] = canonical_json(manifest).encode()
    return files
