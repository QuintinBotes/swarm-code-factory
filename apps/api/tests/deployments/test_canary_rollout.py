"""A canary's live state through the API, and one canary per environment (#226)."""

from __future__ import annotations

import uuid
from collections.abc import Callable

import pytest
from conftest import APPROVER_ID, OTHER_WS_ID, FakeGitHub, FakePolicy, pipeline_body
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker
from test_deployment_risk import _classify

from scf_api.observability.audit import AuditLog
from scf_api.services.deployment_service import DeploymentService
from scf_contracts import UserRole
from scf_contracts.dtos import DeployRules
from scf_deploy.freeze import FakeClock
from scf_deploy.schemas import HealthCheckResult, HealthCheckSpec
from scf_deploy.states import HealthStatus


class Health:
    """The health source: no data yet, so a canary waits, unless set to ``status``."""

    status = HealthStatus.UNKNOWN

    def check(self, spec: HealthCheckSpec, *, deployment_id: uuid.UUID) -> HealthCheckResult:
        return HealthCheckResult(status=self.status, attempts=1, detail=f"{self.status} sample")


@pytest.fixture
def health() -> Health:
    return Health()


@pytest.fixture
def service(
    session_factory: sessionmaker[Session],
    clock: FakeClock,
    policy_rules: DeployRules,
    health: Health,
) -> DeploymentService:
    return DeploymentService(
        session_factory=session_factory,
        audit=AuditLog(),
        policy_reader=FakePolicy(policy_rules),
        ci_reader=FakeGitHub("success"),
        clock=clock,
        health_resolver=lambda cfg: health,
    )


def _canary(
    client_factory: Callable[..., TestClient],
    project_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    *,
    stage: str = "canary",
) -> str:
    """A dev deploy of an enforced gated class, approved, in ``stage``."""
    client_factory(UserRole.ADMIN).put(f"/projects/{project_id}/pipeline", json=pipeline_body())
    _classify(session_factory, "abc123", "enforcing")
    resp = client_factory(UserRole.MEMBER).post(
        f"/projects/{project_id}/deployments", json={"environment": "dev", "commit_sha": "abc123"}
    )
    assert resp.json()["state"] == "awaiting_approval", resp.text
    dep_id = resp.json()["id"]
    approver = client_factory(UserRole.MEMBER, user_id=APPROVER_ID)
    resp = approver.post(f"/deployments/{dep_id}/decision", json={"decision": "approve"})
    assert resp.json()["state"] == stage, resp.text
    return str(dep_id)


def test_a_member_reads_the_live_rollout_and_another_workspace_cannot(
    client_factory: Callable[..., TestClient],
    project_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    dep_id = _canary(client_factory, project_id, session_factory)

    resp = client_factory(UserRole.VIEWER).get(f"/deployments/{dep_id}/rollout")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["strategy"], body["stage"], body["decision"]) == ("canary", "canary", None)
    assert [e["status"] for e in body["evaluations"]] == ["unknown"]
    other = client_factory(UserRole.ADMIN, workspace_id=OTHER_WS_ID)
    assert other.get(f"/deployments/{dep_id}/rollout").status_code == 404


def test_a_direct_promotion_reads_as_direct(
    client_factory: Callable[..., TestClient], project_id: uuid.UUID, health: Health
) -> None:
    health.status = HealthStatus.PASSING
    client_factory(UserRole.ADMIN).put(f"/projects/{project_id}/pipeline", json=pipeline_body())
    member = client_factory(UserRole.MEMBER)
    dep = member.post(
        f"/projects/{project_id}/deployments", json={"environment": "dev", "commit_sha": "abc123"}
    ).json()

    body = member.get(f"/deployments/{dep['id']}/rollout").json()

    assert (body["strategy"], body["stage"], body["evaluations"]) == ("direct", "succeeded", [])


def test_a_second_canary_for_the_environment_is_refused_while_one_is_in_progress(
    client_factory: Callable[..., TestClient],
    project_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    _canary(client_factory, project_id, session_factory)
    _classify(session_factory, "def456", "enforcing")

    resp = client_factory(UserRole.MEMBER).post(
        f"/projects/{project_id}/deployments", json={"environment": "dev", "commit_sha": "def456"}
    )

    assert resp.status_code == 409
    assert "active deployment already exists" in resp.json()["detail"]


def test_an_aborted_canary_is_in_the_audit_log_with_its_breaching_signal(
    client_factory: Callable[..., TestClient],
    project_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    service: DeploymentService,
    health: Health,
) -> None:
    health.status = HealthStatus.FAILING

    dep_id = _canary(client_factory, project_id, session_factory, stage="failed")

    [entry] = [e for e in service._audit.store.all() if e.action == "deployment.canary_aborted"]
    assert entry.target == f"deployment:{dep_id}"
    assert entry.metadata["signal"] == "health check failing: failing sample"
    assert entry.metadata["rollback"] == "needs_person"  # the null provider cannot restore
