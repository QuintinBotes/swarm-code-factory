"""The deployment gate reads the repository's own rules and SCF's record of the commit (#612)."""

from __future__ import annotations

import base64
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from conftest import APPROVER_ID, MEMBER_ID, WS_ID, configure_pipeline, pipeline_body
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.deps import Principal, get_current_principal
from scf_api.observability.audit import AuditLog
from scf_api.services import deploy_gate
from scf_api.services.deploy_gate import GateReaders, gate_readers
from scf_api.services.deployment_service import DeploymentService
from scf_api.settings import get_settings
from scf_contracts import UserRole
from scf_contracts.run_context import MERGE_GUARD_KEY
from scf_db.models import AgentRun, ChangeOutcome, WorkflowRun
from scf_db.models.deployment import Environment
from scf_db.models.enums import RunStatus
from scf_deploy.errors import GateBlockedError
from scf_deploy.freeze import FakeClock
from scf_deploy.health import NullHealthChecker
from scf_integrations.github import GitHubClient

REPO = "github.com/org/api"
SHA, MERGED = "a" * 40, "b" * 40
GREEN = {"name": "build", "status": "completed", "conclusion": "success"}
RED = {"name": "lint", "status": "completed", "conclusion": "failure"}


class FakeGitHub:
    """One repository: its policy file, whether it is there at all, and its check runs."""

    def __init__(self) -> None:
        self.policy: str | None = None
        self.policy_dir = ".scf"
        self.there = True
        self.checks: list[dict[str, Any]] = [GREEN]
        self.app = True
        self.unmerged: set[str] = set()
        self.asked: list[tuple[uuid.UUID, str, dict[str, str]]] = []

    def client(
        self,
        session: Session,
        workspace_id: uuid.UUID,
        repo: str,
        *,
        permissions: dict[str, str],
    ) -> GitHubClient | None:
        self.asked.append((workspace_id, repo, permissions))
        if not self.app:
            return None
        return GitHubClient(token="t", transport=httpx.MockTransport(self._answer))

    def _answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if not self.there:
            return httpx.Response(404, json={"message": "Not Found"})
        if path.endswith("/check-runs"):
            return httpx.Response(200, json={"check_runs": self.checks})
        if path.endswith("/policy.yaml"):
            if self.policy is None or f"/{self.policy_dir}/" not in path:
                return httpx.Response(404, json={"message": "Not Found"})
            content = base64.b64encode(self.policy.encode()).decode()
            return httpx.Response(200, json={"encoding": "base64", "content": content})
        if path == "/repos/org/api/commits/main":
            return httpx.Response(200, json={"sha": SHA})
        if path.startswith("/repos/org/api/compare/main..."):
            ahead = path.rsplit("...", 1)[1] in self.unmerged
            return httpx.Response(200, json={"ahead_by": int(ahead)})
        assert path == "/repos/org/api", path
        return httpx.Response(200, json={"default_branch": "main"})


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(deploy_gate, "workspace_github_client", fake.client)
    return fake


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("SCF_ENVIRONMENT", "staging")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def readers(github: FakeGitHub, session_factory: sessionmaker[Session]) -> GateReaders:
    return gate_readers(WS_ID, session_factory)


@pytest.fixture
def service(
    github: FakeGitHub, session_factory: sessionmaker[Session], clock: FakeClock
) -> DeploymentService:
    """The service as the API builds it, but for its clock and its health checks."""
    return DeploymentService(
        session_factory=session_factory,
        audit=AuditLog(),
        clock=clock,
        health_resolver=lambda config: NullHealthChecker(),
    )


# ---------------------------------------------------------------------- the policy
@pytest.mark.parametrize("policy_dir", [".scf", ".forge"])
def test_the_policy_is_the_one_on_the_repositorys_default_branch(
    github: FakeGitHub, readers: GateReaders, policy_dir: str
) -> None:
    github.policy_dir = policy_dir  # the second is where it was kept before the rename
    github.policy = (
        "repo_id: api\n"
        "deploy_rules: {allow_agent_deploy: true, restricted_environments: [production]}\n"
        "risk_rules: {enforcement: enforcing, default: low}\n"
    )

    rules = readers.policy.deploy_rules(REPO)

    assert (rules.allow_agent_deploy, rules.restricted_environments) == (True, ["production"])
    risk = readers.policy.risk_rules(REPO)
    assert risk is not None and risk.enforcement == "enforcing"
    assert github.asked[0] == (WS_ID, "org/api", {"contents": "read"})


def test_a_repository_with_no_policy_file_has_no_rules(readers: GateReaders) -> None:
    rules = readers.policy.deploy_rules(REPO)
    assert (rules.environments, rules.restricted_environments) == ([], [])
    assert readers.policy.risk_rules(REPO) is None


@pytest.mark.parametrize(
    "setup",
    [
        {"there": False},
        {"policy": "deploy_rules: [a-private-word"},
        {"policy": ""},
        {"policy": "repo_id: api\ndeploy_rules: {environments: a-private-word}"},
    ],
)
def test_a_policy_that_cannot_be_read_is_not_an_empty_one(
    setup: dict[str, Any], github: FakeGitHub, readers: GateReaders
) -> None:
    vars(github).update(setup)
    with pytest.raises(GateBlockedError, match="could not be read") as refused:
        readers.policy.deploy_rules(REPO)
    assert "a-private-word" not in str(refused.value)


def test_only_development_goes_without_a_github_app(
    github: FakeGitHub, readers: GateReaders, monkeypatch: pytest.MonkeyPatch, request: Any
) -> None:
    github.app = False
    assert readers.policy.deploy_rules(REPO).environments == []
    request.getfixturevalue("production")
    with pytest.raises(GateBlockedError, match="no GitHub App"):
        readers.policy.deploy_rules(REPO)


def test_only_development_deploys_an_unplaced_commit_without_a_github_app(
    github: FakeGitHub, readers: GateReaders, request: Any
) -> None:
    github.app = False
    assert readers.policy.on_default_branch(REPO, SHA) is True
    request.getfixturevalue("production")
    with pytest.raises(Exception, match="no GitHub App"):
        readers.policy.on_default_branch(REPO, SHA)


@pytest.mark.parametrize("commit", ["main", "a" * 7, f"../../../other/api/commits/{SHA}"])
def test_only_a_full_hash_is_placed_on_the_default_branch(
    commit: str, readers: GateReaders
) -> None:
    with pytest.raises(ValueError, match="full hash"):
        readers.policy.on_default_branch(REPO, commit)


# --------------------------------------------------------------------- the commit
@pytest.mark.parametrize(
    ("checks", "status"),
    [
        ([GREEN], "success"),
        ([GREEN, RED], "ci_failed: lint"),
        ([{"name": "build", "status": "queued"}], "ci_pending: build"),
        ([], "ci_no_check_runs"),
    ],
)
def test_ci_is_green_when_every_check_run_passed(
    checks: list[dict[str, Any]], status: str, github: FakeGitHub, readers: GateReaders
) -> None:
    github.checks = checks
    assert readers.ci.get_combined_status(REPO, SHA) == status
    assert github.asked == [(WS_ID, "org/api", {"checks": "read"})]


@pytest.mark.parametrize("commit", ["main", "a" * 7, f"../../../other/api/commits/{SHA}"])
def test_ci_is_read_on_a_full_hash_only(
    commit: str, github: FakeGitHub, readers: GateReaders
) -> None:
    with pytest.raises(ValueError, match="full hash"):
        readers.ci.get_combined_status(REPO, commit)
    assert github.asked == []


@pytest.mark.parametrize(
    ("records", "status"),
    [
        ([], None),
        ([{"spec_validated": True, "spec_source": "no_spec"}], None),
        ([{"spec_validated": True, "spec_source": "spec_rollup"}], "pass"),
        ([{"spec_validated": False, "spec_source": "spec_rollup: stale: AC-1"}], "fail"),
        (
            [
                {"spec_validated": False, "read_at": "2026-06-02"},
                {"spec_validated": True, "read_at": "2026-06-01"},
            ],
            "fail",
        ),
    ],
)
def test_a_commits_validation_is_the_merge_gates_newest_record(
    records: list[dict[str, Any]],
    status: str | None,
    readers: GateReaders,
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as s:
        for workspace, head in ((WS_ID, SHA), (uuid.uuid4(), "c" * 40)):
            for record in records:
                context = {MERGE_GUARD_KEY: {"head_commit": head, **record}}
                run = WorkflowRun(workspace_id=workspace, task_id=uuid.uuid4(), context=context)
                s.add(run)
                s.flush()
                agent = AgentRun(
                    workspace_id=workspace, workflow_run_id=run.id, status=RunStatus.SUCCEEDED
                )
                s.add(agent)
                s.flush()
                s.add(
                    ChangeOutcome(
                        workspace_id=workspace,
                        agent_run_id=agent.id,
                        repo_full_name="org/api",
                        pr_number=7,
                        outcome="landed",
                        outcome_at=datetime(2026, 6, 1, tzinfo=UTC),
                        merge_commit_sha=MERGED,
                    )
                )
        s.commit()

    assert readers.validation.validation_status(REPO, SHA) == status
    assert readers.validation.validation_status(REPO, MERGED) == status
    assert readers.validation.validation_status(REPO, "c" * 40) is None  # another workspace's


# -------------------------------------------------------------------- the service
def _request(client: TestClient, project_id: uuid.UUID, **body: Any) -> dict[str, Any]:
    resp = client.post(
        f"/projects/{project_id}/deployments",
        json={"environment": "dev", "commit_sha": SHA, **body},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_an_approved_deployment_reads_the_policy_again(
    github: FakeGitHub, client_factory: Callable[..., TestClient], project_id: uuid.UUID
) -> None:
    configure_pipeline(client_factory(UserRole.ADMIN), project_id)
    github.policy = "repo_id: api\ndeploy_rules: {restricted_environments: [dev]}"
    member = client_factory(UserRole.MEMBER)
    approver = client_factory(UserRole.MEMBER, user_id=APPROVER_ID)

    def approve(deployment: dict[str, Any]) -> dict[str, Any]:
        assert deployment["state"] == "awaiting_approval"
        resp = approver.post(
            f"/deployments/{deployment['id']}/decision", json={"decision": "approve"}
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    assert approve(_request(member, project_id, commit_sha="main"))["state"] == "succeeded"

    waiting = _request(member, project_id)
    github.policy = "repo_id: api\ndeploy_rules: {environments: [staging]}"
    refused = approve(waiting)
    assert refused["state"] == "gate_rejected"
    assert "not declared in deploy_rules" in refused["failure_reason"]


def test_an_unmerged_commit_is_refused_and_a_merged_one_deploys(
    github: FakeGitHub, client_factory: Callable[..., TestClient], project_id: uuid.UUID
) -> None:
    configure_pipeline(client_factory(UserRole.ADMIN), project_id)
    member = client_factory(UserRole.MEMBER)
    github.unmerged = {MERGED}

    refused = _request(member, project_id, commit_sha=MERGED)
    assert refused["state"] == "gate_rejected"
    assert "not on the repository's default branch" in refused["failure_reason"]
    assert _request(member, project_id)["state"] == "succeeded"


def test_a_pipeline_is_not_stored_against_a_policy_that_cannot_be_read(
    github: FakeGitHub, client_factory: Callable[..., TestClient], project_id: uuid.UUID
) -> None:
    github.there = False
    resp = configure_pipeline(client_factory(UserRole.ADMIN), project_id)
    assert resp.status_code == 409
    assert "could not be read" in resp.json()["detail"]["blocking_reasons"][0]


def test_an_approval_takes_a_person(
    github: FakeGitHub, client_factory: Callable[..., TestClient], project_id: uuid.UUID
) -> None:
    configure_pipeline(client_factory(UserRole.ADMIN), project_id)
    github.policy = "repo_id: api\ndeploy_rules: {restricted_environments: [dev]}"
    waiting = _request(client_factory(UserRole.MEMBER, user_id=MEMBER_ID), project_id)
    key = client_factory(UserRole.MEMBER)

    def decide(decides: bool) -> httpx.Response:
        principal = Principal(
            user_id=APPROVER_ID,
            workspace_id=WS_ID,
            role=UserRole.MEMBER,
            auth_method="api_key",
            decides=decides,
        )
        key.app.dependency_overrides[get_current_principal] = lambda: principal  # type: ignore[attr-defined]
        return key.post(f"/deployments/{waiting['id']}/decision", json={"decision": "approve"})

    assert decide(False).status_code == 403
    assert decide(True).json()["state"] == "succeeded"


def test_a_pipeline_shows_no_credential(
    client_factory: Callable[..., TestClient],
    project_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    admin = client_factory(UserRole.ADMIN)
    body = pipeline_body()
    body["environments"][0]["provider_config"] = {
        "provider": "webhook",
        "headers": {"Authorization": "Bearer v"},
    }
    refused = admin.put(f"/projects/{project_id}/pipeline", json=body)
    assert refused.status_code == 422
    assert "secret_name" in refused.text

    configure_pipeline(admin, project_id)
    with session_factory() as s:  # as one stored before this rule
        dev = s.scalars(select(Environment).where(Environment.name == "dev")).one()
        dev.provider_config = {"secret": "v", "headers": {"X-Api-Key": "v", "X-Team": "web"}}
        s.commit()
    shown = admin.get(f"/projects/{project_id}/pipeline").json()
    assert shown["environments"][0]["provider_config"] == {
        "secret": "***",
        "headers": {"X-Api-Key": "***", "X-Team": "web"},
    }
