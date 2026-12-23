"""A completed run's evidence as a Software Factory Specification bundle (#218)."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_api.cli_verify import main
from scf_api.services.attestation_service import AttestationService
from scf_api.services.evidence_export import EvidenceUnavailable, export_evidence
from scf_contracts.attestation import (
    CHANGE_PROVENANCE_PREDICATE_TYPE,
    CHANGESET_PROVENANCE_PREDICATE_TYPE,
)
from scf_contracts.audit import AuditEvent
from scf_db.audit.writer import SqlAuditWriter
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    ApprovalDecision,
    ApprovalRequest,
    Attestation,
    Task,
    User,
    WorkflowRun,
)
from scf_obs.attest.signing import DsseSigner, EnvSigningKeyProvider

SCHEMAS = Path(__file__).resolve().parents[3] / "docs/software-factory-spec/v0.1/schemas"
WS = uuid.UUID("00000000-0000-0000-0000-000000002181")
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-000000002182")
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
BASE, HEAD, OLD = "c" * 40, "a" * 40, "b" * 40
REPO = "acme/widgets"
#: Shaped like a GitHub token; made for this test.
SECRET = "ghp_" + "Ab1" * 12
SIGNER = DsseSigner(
    EnvSigningKeyProvider(
        environ={"SCF_ATTEST_SIGNING_KEY": base64.b64encode(bytes(range(1, 33))).decode()}
    )
)
CONTEXT: dict[str, Any] = {
    "checks": [
        {
            "attempt": 0,
            "head_commit": OLD,
            "checks": [{"id": "lint", "passed": False, "source": "gate"}],
        },
        {
            "attempt": 1,
            "head_commit": HEAD,
            "checks": [
                {
                    "id": "lint",
                    "passed": True,
                    "outcome": "flaky",
                    "source": "gate",
                    "command_sha256": "d" * 64,
                    "output_tail": f"export TOKEN={SECRET}",
                },
                {"id": "independent_review", "passed": True, "source": "model"},
            ],
            "criteria": [
                {
                    "id": "AC-1",
                    "kind": "change",
                    "tests": ["tests/test_a.py::test_a"],
                    "before": [1],
                    "after": [0],
                    "verdict": "proven",
                    "reason": None,
                    "audit": {"would_still_pass": "no", "reason": SECRET, "model": "gpt-6-astra"},
                },
                {
                    "id": "AC-2",
                    "kind": "check",
                    "tests": ["lint"],
                    "before": [],
                    "after": [],
                    "verdict": "proven",
                    "reason": None,
                },
            ],
        },
    ],
    "reviews": [
        {"attempt": 0, "verdict": "request_changes", "reviewer_model": "gpt-6-astra"},
        {
            "attempt": 1,
            "verdict": "approve",
            "reviewer_model": "gpt-6-astra",
            "findings": [{"file": "a.py", "line": 1, "severity": "nit", "statement": SECRET}],
        },
    ],
    "merge_guard": {
        "head_commit": HEAD,
        "ci_checks": [{"name": "build", "outcome": "passed", "conclusion": "success"}],
    },
}
KINDS = {
    "run-record",
    "attestation",
    "check-results",
    "criterion-proof",
    "review-verdict",
    "credential-scope",
    "decision-record",
}


def _seed(
    workflow_db: Any,
    *,
    context: dict[str, Any] = CONTEXT,
    attested: bool = True,
    decided: bool = True,
    credentials: bool = True,
    **run_fields: Any,
) -> uuid.UUID:
    task_id = workflow_db.seed_task(WS)
    with workflow_db.factory() as session:
        task = session.get(Task, task_id)
        task.repo_targets = [{"repo": REPO}]
        run = WorkflowRun(
            workspace_id=WS,
            task_id=task_id,
            context=copy.deepcopy(context),
            started_at=T0,
            **{"completed_at": T0 + timedelta(hours=1), **run_fields},
        )
        session.add(run)
        session.flush()
        for n, head in enumerate((OLD, HEAD)):
            session.add(
                AgentRun(
                    workspace_id=WS,
                    workflow_run_id=run.id,
                    task_id=task_id,
                    model="claude-sonnet-5",
                    inputs={
                        "key": task.key,
                        "objective": "Export a CSV",
                        "description": f"Use {SECRET} to log in",
                        "acceptance_criteria": [{"id": c, "text": c} for c in ("AC-1", "AC-2")],
                    },
                    steps=[
                        {
                            "index": 0,
                            "kind": "tool_call",
                            "tool_call": {"tool": "run_command", "arguments": {"cmd": SECRET}},
                        }
                    ],
                    output={"artifacts": {"head_commit": head, "base_commit": BASE}},
                    created_at=T0 + timedelta(minutes=n),
                )
            )
        session.flush()
        if credentials:
            SqlAuditWriter(session).emit(
                AuditEvent(
                    workspace_id=WS,
                    action="github.token_issued",
                    actor_type="system",
                    target_type="repository",
                    details={
                        "run_id": str(run.id),
                        "repository": REPO,
                        "installation_id": "1",
                        "permissions": {"contents": "write"},
                        "expires_at": "2099-01-01T00:00:00+00:00",
                    },
                )
            )
        if decided:
            person = User(workspace_id=WS, email=f"{uuid.uuid4().hex}@scf.local", role="admin")
            gate = ApprovalRequest(
                workspace_id=WS, workflow_run_id=run.id, gate="pr", status="approved"
            )
            session.add_all([person, gate])
            session.flush()
            session.add(
                ApprovalDecision(
                    workspace_id=WS,
                    approval_request_id=gate.id,
                    approver_user_id=person.id,
                    decision="approve",
                    note=f"fine, but rotate {SECRET}",
                )
            )
        if attested:
            AttestationService(session, signer=SIGNER).attest_pull_request(
                run.id, repository=REPO, head_commit=HEAD
            )
        session.commit()
        return uuid.UUID(str(run.id))


def _export(workflow_db: Any, run_id: uuid.UUID) -> dict[str, bytes]:
    with workflow_db.factory() as session:
        files = export_evidence(session, workspace_id=WS, run_id=run_id)
    assert files is not None
    return files


def _items(files: dict[str, bytes]) -> dict[str, Any]:
    manifest = json.loads(files["manifest.json"])
    return {e["type"]: json.loads(files[e["path"]]) for e in manifest["evidence"]}


def _errors(schema: str, doc: Any) -> list[str]:
    published = json.loads((SCHEMAS / f"{schema}.schema.json").read_text())
    return [e.message for e in Draft202012Validator(published).iter_errors(doc)]


def test_the_bundle_holds_what_the_run_recorded_in_the_published_format(workflow_db) -> None:
    run_id = _seed(workflow_db)
    files = _export(workflow_db, run_id)

    manifest, items = json.loads(files["manifest.json"]), _items(files)
    assert _errors("manifest", manifest) == []
    assert {kind: _errors(kind, doc) for kind, doc in items.items()} == {k: [] for k in KINDS}
    assert manifest["change"] == {
        "repository": REPO,
        "base_revision": BASE,
        "head_revision": HEAD,
    }
    for entry in manifest["evidence"]:
        assert hashlib.sha256(files[entry["path"]]).hexdigest() == entry["digest"]["sha256"]
    assert items["run-record"]["criteria"] == ["AC-1", "AC-2"]
    assert items["check-results"]["checks"] == [
        {
            "id": "lint",
            "outcome": "passed",
            "source": "gate",
            "revision": HEAD,
            "command_digest": {"sha256": "d" * 64},
        },
        {"id": "independent_review", "outcome": "passed", "source": "model", "revision": HEAD},
        {
            "id": "build",
            "outcome": "passed",
            "source": "ci",
            "revision": HEAD,
            "conclusion": "success",
        },
    ]
    change, check = items["criterion-proof"]["criteria"]
    assert (change["tests"], "check" in change) == (["tests/test_a.py::test_a"], False)
    assert (check["tests"], check["check"]) == ([], "lint")
    assert items["criterion-proof"]["audit"] == {
        "auditor": {"identity": "scf-agent:gpt-6-astra", "kind": "agent", "model": "gpt-6-astra"},
        "results": [{"id": "AC-1", "verdict": "passed"}],
    }
    assert items["review-verdict"]["verdict"] == "approve"
    assert items["credential-scope"]["credentials"][0]["permissions"] == {"contents": "write"}
    [decision] = items["decision-record"]["decisions"]
    assert (decision["subject"], decision["decider"]["kind"]) == ("change", "person")


def test_the_attestation_is_the_stored_envelope_not_a_new_signature(workflow_db) -> None:
    run_id = _seed(workflow_db)
    with workflow_db.factory() as session:
        stored = AttestationService(session, signer=SIGNER).attest_pull_request(
            run_id, repository=REPO, head_commit=HEAD
        )
    assert _items(_export(workflow_db, run_id))["attestation"] == stored.envelope


def _without(*path: str) -> dict[str, Any]:
    context = copy.deepcopy(CONTEXT)
    if path[0] == "criteria":
        for attempt in context["checks"]:
            attempt.pop("criteria", None)
    else:
        for key in path:
            del context[key]
    return context


@pytest.mark.parametrize(
    ("missing", "seed"),
    [
        ({"attestation"}, {"attested": False}),
        ({"decision-record"}, {"decided": False}),
        ({"credential-scope"}, {"credentials": False}),
        ({"review-verdict"}, {"context": _without("reviews")}),
        ({"criterion-proof"}, {"context": _without("criteria")}),
        (
            {"check-results", "criterion-proof", "review-verdict"},
            {"context": _without("checks", "merge_guard")},
        ),
    ],
)
def test_evidence_that_was_not_recorded_is_absent(workflow_db, missing, seed) -> None:
    files = _export(workflow_db, _seed(workflow_db, **seed))
    assert set(_items(files)) == KINDS - missing
    assert json.loads(files["manifest.json"])["claimed_level"] == "traceable"


def test_records_of_another_commit_or_an_unfinished_review_do_not_count(workflow_db) -> None:
    context = copy.deepcopy(CONTEXT)
    context["merge_guard"]["head_commit"] = OLD
    context["reviews"][1]["truncated"] = True
    items = _items(_export(workflow_db, _seed(workflow_db, context=context)))
    assert "review-verdict" not in items
    assert "ci" not in {c["source"] for c in items["check-results"]["checks"]}


def test_the_review_of_another_repository_does_not_count(workflow_db) -> None:
    """A run over several repositories (#381): the bundle is about the primary's change."""
    context = copy.deepcopy(CONTEXT)
    for record in (*context["checks"], *context["reviews"]):
        record["repository"] = REPO
    own = context["reviews"][-1]
    context["reviews"].insert(0, {**own, "repository": "acme/web", "verdict": "request_changes"})
    items = _items(_export(workflow_db, _seed(workflow_db, context=context)))
    assert items["review-verdict"]["verdict"] == own["verdict"] == "approve"

    context["reviews"] = context["reviews"][:1]
    assert "review-verdict" not in _items(_export(workflow_db, _seed(workflow_db, context=context)))


def test_a_change_only_a_policy_approved_says_no_person_decided(workflow_db) -> None:
    run_id = _seed(workflow_db, decided=False)
    with workflow_db.factory() as session:
        session.add(
            ApprovalRequest(
                workspace_id=WS,
                workflow_run_id=run_id,
                gate="pr",
                status="approved",
                decided_at=T0,
                payload={"policy_decider": f"policy:low-risk@sha256:{'e' * 64}"},
            )
        )
        session.commit()
    record = _items(_export(workflow_db, run_id))["decision-record"]
    assert record == {"human_decisions": False, "decisions": []}


def test_the_bundle_holds_no_secret_prompt_or_tool_argument(workflow_db) -> None:
    files = _export(workflow_db, _seed(workflow_db))
    payload = json.loads(
        next(v for k, v in files.items() if k.startswith("evidence/attestation-"))
    )["payload"]
    everything = b"".join(files.values()) + base64.b64decode(payload)
    for text in (SECRET, "Export a CSV", "log in", "rotate", "TOKEN="):
        assert text.encode() not in everything, text


def test_a_secret_shaped_value_inside_an_item_stops_the_export(workflow_db) -> None:
    context = copy.deepcopy(CONTEXT)
    context["checks"][1]["criteria"][0]["tests"] = [f"tests/{SECRET}.py"]
    run_id = _seed(workflow_db, context=context)
    with pytest.raises(EvidenceUnavailable, match="criterion-proof") as refused:
        _export(workflow_db, run_id)
    assert SECRET not in str(refused.value)


def test_the_work_item_revision_changes_with_what_the_run_read(workflow_db) -> None:
    run_id = _seed(workflow_db)
    before = json.loads(_export(workflow_db, run_id)["manifest.json"])["work_item"]
    with workflow_db.factory() as session:  # the board item is edited later: same revision
        task = session.get(Task, session.get(WorkflowRun, run_id).task_id)
        task.title = "Something else"
        session.commit()
    assert json.loads(_export(workflow_db, run_id)["manifest.json"])["work_item"] == before
    with workflow_db.factory() as session:
        for run in session.query(AgentRun).filter(AgentRun.workflow_run_id == run_id):
            run.inputs = {**run.inputs, "objective": "Export JSON"}
        session.commit()
    after = json.loads(_export(workflow_db, run_id)["manifest.json"])["work_item"]
    assert after["id"] == before["id"] and after["revision"] != before["revision"]


def test_exporting_twice_gives_the_same_bytes(workflow_db) -> None:
    run_id = _seed(workflow_db)
    assert _export(workflow_db, run_id) == _export(workflow_db, run_id)


def test_a_run_that_cannot_make_a_bundle_is_refused(workflow_db) -> None:
    unfinished = _seed(workflow_db, completed_at=None)
    with pytest.raises(EvidenceUnavailable, match="not completed"):
        _export(workflow_db, unfinished)
    unchanged = _seed(workflow_db)
    with workflow_db.factory() as session:
        for run in session.query(AgentRun).filter(AgentRun.workflow_run_id == unchanged):
            run.output = {}
        session.commit()
    with pytest.raises(EvidenceUnavailable, match="no change"):
        _export(workflow_db, unchanged)


def test_a_run_of_another_workspace_is_not_found(workflow_db) -> None:
    run_id = _seed(workflow_db)
    with workflow_db.factory() as session:
        assert export_evidence(session, workspace_id=OTHER_WS, run_id=run_id) is None
        assert export_evidence(session, workspace_id=WS, run_id=uuid.uuid4()) is None


def test_the_command_writes_a_new_directory_only(
    workflow_db, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite:///{tmp_path / 'scf.db'}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    workflow_db.factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    run_id = _seed(workflow_db)
    engine.dispose()
    out = tmp_path / "bundle"

    def export(workspace: uuid.UUID = WS, db: str = url) -> int:
        command = ["--export-evidence", str(run_id), "--workspace", str(workspace)]
        return main([*command, "--out", str(out), *(["--database-url", db] if db else [])])

    assert export(workspace=OTHER_WS) == 1
    assert "not found" in capsys.readouterr().err
    assert not out.exists()
    assert export() == 0
    assert (out / "manifest.json").read_bytes() == _export(workflow_db, run_id)["manifest.json"]
    assert export() == 1  # never mixes two bundles
    assert main(["--export-evidence", str(run_id), "--out", str(out)]) == 1
    monkeypatch.delenv("SCF_DATABASE_URL", raising=False)
    out = tmp_path / "other"
    assert export(db="") == 3


# --- the specification's own statement (#1068) --- #


def _record_change(workflow_db: Any, run_id: uuid.UUID, head: str, **recorded: Any) -> None:
    """Give the run that left ``head`` what a run records since #1068, and ``recorded``."""
    with workflow_db.factory() as session:
        [row] = [
            r
            for r in session.query(AgentRun).filter_by(workflow_run_id=run_id)
            if r.output["artifacts"].get("head_commit") == head
        ]
        for column in ("model", "inputs"):
            if column in recorded:
                setattr(row, column, recorded.pop(column))
        artifacts = {**row.output["artifacts"], "policy_sha256": "e" * 64, **recorded}
        row.output = {"artifacts": artifacts}
        session.commit()


def _attest(workflow_db: Any, run_id: uuid.UUID, phase: Any = "pr") -> dict[str, Any]:
    with workflow_db.factory() as session:
        row = AttestationService(session, signer=SIGNER).attest_pull_request(
            run_id, repository=REPO, head_commit=HEAD, phase=phase
        )
        session.commit()
        assert row.predicate_type == CHANGESET_PROVENANCE_PREDICATE_TYPE
        return dict(row.envelope)


def _stored(workflow_db: Any, run_id: uuid.UUID, kind: str) -> list[dict[str, Any]]:
    with workflow_db.factory() as session:
        rows = session.query(Attestation).filter_by(workflow_run_id=run_id, predicate_type=kind)
        return [dict(r.envelope) for r in rows]


def _statement(envelope: dict[str, Any]) -> dict[str, Any]:
    return dict(json.loads(base64.b64decode(envelope["payload"])))


def test_the_specifications_statement_is_signed_once_beside_scfs_own(workflow_db) -> None:
    run_id = _seed(workflow_db, attested=False)
    _record_change(workflow_db, run_id, HEAD)
    own = [_attest(workflow_db, run_id, phase) for phase in ("pr", "merge", "pr", "merge")]
    assert own[0] == own[2] != own[1] == own[3]

    assert len(_stored(workflow_db, run_id, CHANGESET_PROVENANCE_PREDICATE_TYPE)) == 2
    [envelope] = _stored(workflow_db, run_id, CHANGE_PROVENANCE_PREDICATE_TYPE)
    files = _export(workflow_db, run_id)
    manifest, items = json.loads(files["manifest.json"]), _items(files)
    assert items["attestation"] == envelope, "exported as signed"
    assert [e["type"] for e in manifest["evidence"]].count("attestation") == 1
    assert manifest["claimed_level"] == "attested"
    statement = _statement(envelope)
    assert _errors("statement", statement) == []
    assert _errors("change-provenance", statement["predicate"]) == []
    assert statement["subject"] == [{"name": REPO, "digest": {"gitCommit": HEAD}}]
    assert statement["predicate"] == {
        "work_item": manifest["work_item"],
        **manifest["change"],
        "run_id": str(run_id),
        "builders": [{"identity": "scf-agent:claude-sonnet-5", "model": "claude-sonnet-5"}],
        "policy_digest": {"sha256": "e" * 64},
        "isolation_tier": "worktree",
    }


def test_the_statement_names_every_model_whose_commits_are_in_the_change(workflow_db) -> None:
    """HEAD continues a run that fell back; an attempt whose commit was dropped, and one
    that left the head as it found it, wrote none of it (ATT-07)."""
    run_id = _seed(workflow_db, attested=False)
    continued = {"key": "K", "context": {"revision_branch": {"branch": "b", "head": OLD}}}
    _record_change(workflow_db, run_id, HEAD, inputs=continued)
    fell_back = {"from": "gpt-6-sable", "to": "gpt-6-lyra"}
    _record_change(workflow_db, run_id, OLD, model="gpt-6-sable", model_fallback=fell_back)
    left_it = {"key": "K", "context": {"revision_branch": {"branch": "b", "head": HEAD}}}
    with workflow_db.factory() as session:
        for minute, model, head, inputs in (
            (5, "dropped-model", "f" * 40, {"key": "K"}),
            (6, "idle-model", HEAD, left_it),
        ):
            artifacts = {"head_commit": head, "base_commit": BASE, "policy_sha256": "e" * 64}
            session.add(
                AgentRun(
                    workspace_id=WS,
                    workflow_run_id=run_id,
                    model=model,
                    inputs=inputs,
                    output={"artifacts": artifacts},
                    created_at=T0 + timedelta(minutes=minute),
                )
            )
        session.commit()
    _attest(workflow_db, run_id)
    [envelope] = _stored(workflow_db, run_id, CHANGE_PROVENANCE_PREDICATE_TYPE)
    named = [b["model"] for b in _statement(envelope)["predicate"]["builders"]]
    assert named == ["claude-sonnet-5", "gpt-6-lyra", "gpt-6-sable"]


def test_a_bundle_whose_record_differs_from_the_signed_statement_claims_less(workflow_db) -> None:
    run_id = _seed(workflow_db, attested=False)
    _record_change(workflow_db, run_id, HEAD)
    _attest(workflow_db, run_id)
    _record_change(workflow_db, run_id, HEAD, inputs={"key": "K", "objective": "Another"})
    manifest = json.loads(_export(workflow_db, run_id)["manifest.json"])
    assert manifest["claimed_level"] == "traceable"
