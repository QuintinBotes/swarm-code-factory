"""A deploy finds its change's risk however it names the change (#335 criteria 1 to 3).

The change was classified at its agent branch's head; its pull request was squash
merged, so the base branch got a commit with another hash. A deploy may name the
head, the merge commit, an abbreviated hash or a branch: each gets the same gate.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from conftest import WS_ID, FakeGitHub, FakePolicy, configure_pipeline
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.observability.audit import AuditLog
from scf_api.services.deployment_service import DeploymentService
from scf_contracts import GateRequirements, RiskClass, RiskRules, UserRole
from scf_contracts.dtos import DeployRules
from scf_db.models import (
    AgentRun,
    ChangeOutcome,
    Deployment,
    RiskClassification,
    RiskGateObservation,
)
from scf_db.models.enums import RunStatus
from scf_deploy.freeze import FakeClock
from scf_deploy.health import NullHealthChecker

HEAD = "a" * 40
MERGE = "b" * 40
UNRELATED = "c" * 40


class FakeHost:
    """The repository host: which commit each ref names."""

    def commit_sha(self, repo: str, ref: str) -> str:
        # An unknown ref raises, as the host's 404 does.
        return {"main": MERGE, "bbbbbbb": MERGE, "aaaaaaa": HEAD}[ref]


@pytest.fixture
def risk_mode() -> str:
    return "enforcing"


@pytest.fixture
def service(
    session_factory: sessionmaker[Session],
    clock: FakeClock,
    policy_rules: DeployRules,
    risk_mode: str,
) -> DeploymentService:
    gated = GateRequirements(
        risk_class=RiskClass.HIGH, approvals=2, deploy_mode="gated", red_team=False, self_eval=True
    )
    with session_factory() as s:
        run = AgentRun(workspace_id=WS_ID, status=RunStatus.SUCCEEDED)
        s.add(run)
        s.flush()
        s.add(
            RiskClassification(
                workspace_id=WS_ID,
                commit_sha=HEAD,
                agent_run_id=run.id,
                derived_class=RiskClass.HIGH,
                final_class=RiskClass.HIGH,
                enforcement_mode=risk_mode,
                class_requirements={"high": gated.model_dump(mode="json")},
            )
        )
        s.add(
            ChangeOutcome(
                workspace_id=WS_ID,
                agent_run_id=run.id,
                repo_full_name="org/api",
                pr_number=7,
                outcome="landed",
                outcome_at=datetime(2026, 6, 1, tzinfo=UTC),
                merge_commit_sha=MERGE,
            )
        )
        s.commit()
    risk = RiskRules.model_validate({"enforcement": risk_mode, "default": "low"})
    return DeploymentService(
        session_factory=session_factory,
        audit=AuditLog(),
        policy_reader=FakePolicy(policy_rules, risk),
        ci_reader=FakeGitHub("success"),
        commit_resolver=FakeHost(),
        clock=clock,
        health_resolver=lambda config: NullHealthChecker(),
    )


def _deploy(client_factory: Callable[..., TestClient], project_id: uuid.UUID, ref: str):
    configure_pipeline(client_factory(UserRole.ADMIN), project_id)
    return client_factory(UserRole.MEMBER).post(
        f"/projects/{project_id}/deployments", json={"environment": "dev", "commit_sha": ref}
    )


@pytest.mark.parametrize(
    ("ref", "full"),
    [(HEAD, HEAD), (MERGE, MERGE), ("aaaaaaa", HEAD), ("bbbbbbb", MERGE), ("main", MERGE)],
)
def test_every_name_of_the_change_gets_the_same_gate_decision(
    client_factory: Callable[..., TestClient],
    project_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    ref: str,
    full: str,
) -> None:
    resp = _deploy(client_factory, project_id, ref)

    assert resp.status_code == 201, resp.text
    assert (resp.json()["commit_sha"], resp.json()["state"]) == (full, "awaiting_approval")
    with session_factory() as s:
        rows = list(s.scalars(select(RiskGateObservation)))
    assert [(r.actual_decision, r.risk_decision) for r in rows] == [("auto", "gated")]


def test_a_commit_of_another_change_is_not_gated_by_this_ones_class(
    client_factory: Callable[..., TestClient], project_id: uuid.UUID
) -> None:
    resp = _deploy(client_factory, project_id, UNRELATED)
    assert resp.json()["state"] == "succeeded"


def test_an_unresolvable_ref_is_refused_with_a_reason_when_the_repository_enforces(
    client_factory: Callable[..., TestClient],
    project_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    resp = _deploy(client_factory, project_id, "no-such-branch")

    assert resp.status_code == 409, resp.text
    assert "could not be resolved" in resp.json()["detail"]["blocking_reasons"][0]
    with session_factory() as s:
        assert list(s.scalars(select(Deployment))) == []


@pytest.mark.parametrize("risk_mode", ["shadow"])
def test_an_unresolvable_ref_in_shadow_mode_deploys_as_before_and_records_nothing(
    client_factory: Callable[..., TestClient],
    project_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    resp = _deploy(client_factory, project_id, "no-such-branch")

    assert resp.status_code == 201, resp.text
    assert (resp.json()["commit_sha"], resp.json()["state"]) == ("no-such-branch", "succeeded")
    with session_factory() as s:
        assert list(s.scalars(select(RiskGateObservation))) == []
