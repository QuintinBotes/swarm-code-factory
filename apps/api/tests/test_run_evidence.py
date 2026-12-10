"""``GET /workflow/runs/{id}/evidence`` (#619): a run's five trust marks in one shape."""

from __future__ import annotations

import base64
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from scf_api.deps import Principal
from scf_api.main import create_app
from scf_api.services.attestation_service import AttestationService
from scf_contracts import UserRole
from scf_db.models import AgentRun, RedTeamRecord, RiskClassification, Task, WorkflowRun
from scf_obs.attest.signing import DsseSigner, EnvSigningKeyProvider

WS = uuid.UUID("00000000-0000-0000-0000-0000000006b1")
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-0000000006b2")
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
HEAD, OLD = "a" * 40, "b" * 40
REPO = "acme/widgets"

SIGNER = DsseSigner(
    EnvSigningKeyProvider(
        environ={"SCF_ATTEST_SIGNING_KEY": base64.b64encode(bytes(range(1, 33))).decode()}
    )
)
UNKNOWN = {
    "criteria": {"verdict": "unknown", "proven": None, "total": 0},
    "checks": {"verdict": "unknown", "passed": None, "total": None, "checks": [], "ci": "unknown"},
    "review": {
        "verdict": "unknown",
        "reason": None,
        "builder_family": "unknown",
        "reviewer_family": "unknown",
    },
    "red_team": {"verdict": "unknown", "reason": None},
    "risk": {"risk_class": "unknown", "reasons": []},
    "attestation_id": None,
}


@pytest.fixture
def client(authenticate_app: Callable[..., FastAPI], workflow_db) -> TestClient:
    app = workflow_db.install(create_app())
    viewer = Principal(
        user_id=uuid.uuid4(),
        workspace_id=WS,
        role=UserRole.VIEWER,
        email="viewer@acme.test",
        auth_method="test",
        scopes=["*"],
    )
    authenticate_app(app, viewer)
    return TestClient(app)


def _check(name: str, passed: bool = True, **more: Any) -> dict[str, Any]:
    return {"id": name, "passed": passed, "source": "gate", **more}


def _attempt(head: str = HEAD, attempt: int = 0, **more: Any) -> dict[str, Any]:
    return {"attempt": attempt, "head_commit": head, "checks": [_check("tests")], **more}


def _seed(
    workflow_db,
    *,
    context: dict[str, Any] | None = None,
    heads: tuple[str, ...] = (HEAD,),
    criteria: int = 0,
    workspace_id: uuid.UUID = WS,
) -> uuid.UUID:
    task_id = workflow_db.seed_task(workspace_id)
    with workflow_db.factory() as session:
        task = session.get(Task, task_id)
        task.repo_targets = [{"repo": REPO}]
        task.acceptance_criteria = [{"id": f"AC{n}", "text": "x"} for n in range(criteria)]
        run = WorkflowRun(workspace_id=workspace_id, task_id=task_id, context=context or {})
        session.add(run)
        session.flush()
        for n, head in enumerate(heads):
            session.add(
                AgentRun(
                    workspace_id=workspace_id,
                    workflow_run_id=run.id,
                    task_id=task_id,
                    model="claude-sonnet-5",
                    output={"artifacts": {"head_commit": head, "base_commit": "c" * 40}},
                    created_at=T0 + timedelta(minutes=n),
                )
            )
        session.commit()
        return run.id


def _add(workflow_db, *rows: Any) -> None:
    with workflow_db.factory() as session:
        session.add_all(rows)
        session.commit()


def _scan(run_id: uuid.UUID, verdict: str, kind: str, **evidence: Any) -> RedTeamRecord:
    return RedTeamRecord(
        workspace_id=WS, workflow_run_id=run_id, verdict=verdict, kind=kind, evidence=evidence
    )


def _risk(run_id: uuid.UUID, derived: str = "low", **more: Any) -> RiskClassification:
    return RiskClassification(
        **{
            "workspace_id": WS,
            "workflow_run_id": run_id,
            "commit_sha": HEAD,
            "derived_class": derived,
            "final_class": derived,
            "enforcement_mode": "shadow",
            **more,
        }
    )


def _evidence(client: TestClient, run_id: uuid.UUID) -> dict[str, Any]:
    resp = client.get(f"/workflow/runs/{run_id}/evidence")
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_a_run_with_every_mark(client: TestClient, workflow_db) -> None:
    checks = [
        _check("lint"),
        _check("tests"),
        _check("criterion_proof"),
        _check("independent_review", source="model"),
        _check("red_team", source="model"),
    ]
    run_id = _seed(
        workflow_db,
        heads=(OLD, HEAD),
        criteria=2,
        context={
            "checks": [
                _attempt(OLD, 0, checks=[_check("lint", passed=False)]),
                _attempt(
                    HEAD,
                    1,
                    checks=checks,
                    criteria=[{"id": f"AC{n}", "verdict": "proven"} for n in range(2)],
                ),
            ],
            "reviews": [
                {"attempt": 0, "verdict": "request_changes"},
                {
                    "attempt": 1,
                    "verdict": "approve",
                    "builder_model": "claude-sonnet-5",
                    "reviewer_model": "gpt-5",
                },
            ],
            "merge_guard": {"head_commit": HEAD, "ci_status_green": True, "ci_reason": None},
        },
    )
    _add(
        workflow_db,
        _scan(run_id, "survived", "failing_test", phase="pr", head_commit=HEAD),
        _risk(run_id, matched_rule_ids=["docs-only"]),
    )
    with workflow_db.factory() as session:
        attestation = AttestationService(session, signer=SIGNER).attest_pull_request(
            run_id, repository=REPO, head_commit=HEAD
        )
        session.commit()
        builders = select(AgentRun.id).where(AgentRun.workflow_run_id == run_id)
        newest = session.scalars(builders.order_by(AgentRun.created_at.desc())).first()

    assert _evidence(client, run_id) == {
        "workflow_run_id": str(run_id),
        "title": "workflow task",
        "agent_run_id": str(newest),
        "head_commit": HEAD,
        "criteria": {"verdict": "proven", "proven": 2, "total": 2},
        "checks": {
            "verdict": "passed",
            "passed": 2,
            "total": 2,
            "checks": [{"name": "lint", "passed": True}, {"name": "tests", "passed": True}],
            "ci": "passed",
        },
        "review": {
            "verdict": "approve",
            "reason": None,
            "builder_family": "anthropic",
            "reviewer_family": "openai",
        },
        "red_team": {"verdict": "survived", "reason": None},
        "risk": {"risk_class": "low", "reasons": ["rule:docs-only"]},
        "attestation_id": str(attestation.id),
    }


def test_a_run_with_nothing_recorded_reads_unknown(client: TestClient, workflow_db) -> None:
    run_id = _seed(workflow_db, heads=())
    assert _evidence(client, run_id) == {
        "workflow_run_id": str(run_id),
        "title": "workflow task",
        "agent_run_id": None,
        "head_commit": None,
        **UNKNOWN,
    }


def test_an_earlier_commits_evidence_is_not_the_newest_ones(
    client: TestClient, workflow_db
) -> None:
    """A revision not yet checked shows no mark its earlier commit earned."""
    run_id = _seed(
        workflow_db,
        heads=(OLD, HEAD),
        context={
            "checks": [_attempt(OLD, 0, criteria=[{"id": "AC0", "verdict": "proven"}])],
            "reviews": [{"attempt": 0, "verdict": "approve"}],
            "merge_guard": {"head_commit": OLD, "ci_status_green": True},
        },
    )
    _add(
        workflow_db,
        _scan(run_id, "survived", "failing_test", phase="pr", head_commit=OLD),
        _risk(run_id, commit_sha=OLD),
    )
    with workflow_db.factory() as session:
        AttestationService(session, signer=SIGNER).attest_pull_request(
            run_id, repository=REPO, head_commit=OLD
        )
        session.commit()
    found = _evidence(client, run_id)
    assert found.pop("head_commit") == HEAD
    for key in ("workflow_run_id", "title", "agent_run_id"):
        found.pop(key)
    # The builder's own model is known; nothing has judged its commit.
    assert found == {**UNKNOWN, "review": {**UNKNOWN["review"], "builder_family": "anthropic"}}


@pytest.mark.parametrize(
    ("verdicts", "mark"),
    [
        (["proven", "unproven"], {"verdict": "unproven", "proven": 1, "total": 2}),
        (["proven", "waiting_for_person"], {"verdict": "unproven", "proven": 1, "total": 2}),
        (None, {"verdict": "unknown", "proven": None, "total": 3}),
    ],
)
def test_criteria(
    client: TestClient, workflow_db, verdicts: list[str] | None, mark: dict[str, Any]
) -> None:
    proof = {"criteria": [{"id": v, "verdict": v} for v in verdicts]} if verdicts else {}
    run_id = _seed(workflow_db, criteria=3, context={"checks": [_attempt(**proof)]})
    assert _evidence(client, run_id)["criteria"] == mark


@pytest.mark.parametrize(
    ("checks", "verdict", "counts"),
    [
        ([_check("lint"), _check("tests", passed=False)], "failed", (1, 2)),
        ([], "failed", (0, 0)),  # none declared is a failed attempt, not a pass
        ([_check("tests"), _check("e2e", source="builder")], "passed", (1, 1)),
        ([{"id": "tests", "passed": True}], "passed", (1, 1)),  # recorded before #394
    ],
)
def test_checks(
    client: TestClient, workflow_db, checks: list[dict], verdict: str, counts: tuple[int, int]
) -> None:
    run_id = _seed(workflow_db, context={"checks": [_attempt(checks=checks)]})
    mark = _evidence(client, run_id)["checks"]
    assert (mark["verdict"], mark["passed"], mark["total"]) == (verdict, *counts)
    assert mark["ci"] == "unknown"


@pytest.mark.parametrize(
    ("guard", "ci"),
    [
        ({"ci_status_green": False, "ci_reason": "ci_failed: tests"}, "failed"),
        ({"ci_status_green": False, "ci_reason": "ci_unreadable: no head"}, "unreadable"),
        ({"ci_status_green": False, "ci_reason": None}, "unknown"),
    ],
)
def test_ci_that_is_not_green(client: TestClient, workflow_db, guard: dict, ci: str) -> None:
    run_id = _seed(workflow_db, context={"merge_guard": {"head_commit": HEAD, **guard}})
    assert _evidence(client, run_id)["checks"]["ci"] == ci


@pytest.mark.parametrize(
    ("review", "verdict", "reason"),
    [
        ({"refused": "reviewer_same_family"}, "not_run", "reviewer_same_family"),
        ({"verdict": "approve", "truncated": True}, "approve", "diff_truncated"),
        (
            {"verdict": "request_changes", "reason": "unparseable_verdict"},
            "request_changes",
            "unparseable_verdict",
        ),
    ],
)
def test_review(
    client: TestClient, workflow_db, review: dict, verdict: str, reason: str | None
) -> None:
    run_id = _seed(
        workflow_db, context={"checks": [_attempt()], "reviews": [{"attempt": 0, **review}]}
    )
    mark = _evidence(client, run_id)["review"]
    assert (mark["verdict"], mark["reason"]) == (verdict, reason)
    assert (mark["builder_family"], mark["reviewer_family"]) == ("anthropic", "unknown")


@pytest.mark.parametrize(
    ("verdict", "kind", "evidence", "mark"),
    [
        (
            "not_run",
            "not_run",
            {"head_commit": HEAD, "reason": "red_team_off"},
            ("not_run", "red_team_off"),
        ),
        ("blocked", "failing_test", {"head_commit": HEAD}, ("blocked", "failing_test")),
        ("parked", "parked", {"head_commit": HEAD}, ("unknown", None)),
        # A scan that names no commit says nothing of the run's commit.
        ("survived", "failing_test", {"phase": "pr"}, ("unknown", None)),
    ],
)
def test_adversary(
    client: TestClient, workflow_db, verdict: str, kind: str, evidence: dict, mark: tuple
) -> None:
    run_id = _seed(workflow_db)
    _add(workflow_db, _scan(run_id, verdict, kind, **evidence))
    found = _evidence(client, run_id)["red_team"]
    assert (found["verdict"], found["reason"]) == mark


def test_before_a_commit_the_adversary_did_not_run(client: TestClient, workflow_db) -> None:
    run_id = _seed(workflow_db, heads=())
    _add(workflow_db, _scan(run_id, "not_run", "not_run", phase="spec", reason="no_candidate_diff"))
    found = _evidence(client, run_id)["red_team"]
    assert found == {"verdict": "not_run", "reason": "no_candidate_diff"}


@pytest.mark.parametrize(
    ("row", "mark"),
    [
        ({}, ("low", ["default"])),
        ({"derived": "critical", "fallback_applied": True}, ("critical", ["fallback"])),
        # A lower final class nobody named ships as the derived one.
        ({"derived": "high", "final_class": "low"}, ("high", ["default"])),
        (
            {
                "derived": "high",
                "final_class": "low",
                "matched_rule_ids": ["auth"],
                "override_approver": "user:x",
                "override_reason": "reverted",
            },
            ("low", ["rule:auth", "override"]),
        ),
    ],
)
def test_risk(client: TestClient, workflow_db, row: dict, mark: tuple) -> None:
    run_id = _seed(workflow_db)
    _add(workflow_db, _risk(run_id, **row))
    found = _evidence(client, run_id)["risk"]
    assert (found["risk_class"], found["reasons"]) == mark


def test_another_workspaces_run_or_none_is_404(client: TestClient, workflow_db) -> None:
    foreign = _seed(
        workflow_db, workspace_id=OTHER_WS, context={"checks": [_attempt()], "reviews": []}
    )
    answers = [client.get(f"/workflow/runs/{i}/evidence") for i in (foreign, uuid.uuid4())]
    assert [a.status_code for a in answers] == [404, 404]
    assert HEAD not in answers[0].text
