"""A run's pull request state and the first thing blocking its merge (#388)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any, ClassVar

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_api.auth.service import AuthService
from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers.agent import (
    get_pull_request_client_factory,
    get_pull_request_status_cache,
)
from scf_api.services import pull_request_status as prs
from scf_api.services.pull_request_status import (
    Snapshot,
    StatusCache,
    blocked_reason,
    latest_reviews,
    workspace_github_client,
)
from scf_contracts import PRState, UserRole
from scf_contracts.enums import APIKeyKind
from scf_db.models import (
    AgentRun,
    ApprovalGate,
    ApprovalRequest,
    ApprovalStatus,
    AuditLog,
    RepoProvider,
    RepositoryConnection,
    Workspace,
)
from scf_db.models.enums import RunStatus
from scf_integrations.errors import GitHubError
from scf_integrations.github import Review
from scf_integrations.github_auth import WORKSPACE_SECRET_NAME

#: The workspace the ``agent_session`` fixture seeds (kept local, per repo convention).
TEST_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
REPO = "org/api"
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-0000000388b2")

GREEN = {"name": "ci", "status": "completed", "conclusion": "success"}
RED = {"name": "lint", "status": "completed", "conclusion": "failure"}
RUNNING = {"name": "e2e", "status": "in_progress", "conclusion": None}


def _open(**kw: Any) -> Snapshot:
    return Snapshot(**{"state": PRState.OPEN, "mergeable_state": "clean", **kw})


# --- criterion 2: one test per code, in order --------------------------------------------


@pytest.mark.parametrize(
    ("snapshot", "code", "detail"),
    [
        (_open(state=PRState.DRAFT, checks=[RED]), "draft", None),
        (_open(checks=[GREEN, RED, RUNNING]), "checks_failing", "lint"),
        (_open(checks=[GREEN, RUNNING], required_checks=["build"]), "checks_pending", "e2e"),
        (
            _open(checks=[GREEN], required_checks=["build"], reviews={"a": "CHANGES_REQUESTED"}),
            "required_check_missing",
            "build",
        ),
        (
            _open(reviews={"a": "CHANGES_REQUESTED", "b": "APPROVED"}, required_approvals=2),
            "changes_requested",
            "a",
        ),
        (
            _open(reviews={"b": "APPROVED"}, required_approvals=2, mergeable=False),
            "needs_approval",
            "1/2",
        ),
        (_open(mergeable=False, mergeable_state="dirty"), "merge_conflict", None),
        (_open(mergeable_state="behind", gate_held=True), "base_behind", None),
        (_open(gate_held=True), "scf_gate_held", None),
        (_open(mergeable_state="unknown"), "unknown", "unknown"),
        (_open(mergeable_state=None), "unknown", None),
        (_open(mergeable_state="blocked"), "unknown", "blocked"),
    ],
    ids=lambda v: v if isinstance(v, str) else None,
)
def test_the_first_reason_that_holds_is_reported(
    snapshot: Snapshot, code: str, detail: str | None
) -> None:
    reason = blocked_reason(snapshot)
    assert reason is not None
    assert (reason.code, reason.detail) == (code, detail)


@pytest.mark.parametrize(
    "snapshot",
    [
        _open(checks=[GREEN], reviews={"a": "APPROVED"}, required_approvals=1),
        _open(mergeable_state="has_hooks"),
        Snapshot(state=PRState.MERGED, checks=[RED], gate_held=True),
        Snapshot(state=PRState.CLOSED, mergeable_state="dirty"),
    ],
)
def test_nothing_blocks_a_clear_merged_or_closed_pull_request(snapshot: Snapshot) -> None:
    assert blocked_reason(snapshot) is None


def test_a_comment_does_not_replace_a_reviewers_verdict() -> None:
    reviews = [
        Review(user="a", state="CHANGES_REQUESTED"),
        Review(user="a", state="COMMENTED"),
        Review(user="b", state="COMMENTED"),
        Review(user="c", state="CHANGES_REQUESTED"),
        Review(user="c", state="APPROVED"),
    ]
    assert latest_reviews(reviews) == {"a": "CHANGES_REQUESTED", "b": "COMMENTED", "c": "APPROVED"}


# --- criteria 1 and 3: the route ----------------------------------------------------------


class FakeGitHub:
    def __init__(self, pr: dict[str, Any]) -> None:
        self.pr = pr
        self.checks = [GREEN, RED]
        self.reviews = [Review(user="rev", state="APPROVED")]
        self.rules: tuple[list[str], int] = (["ci"], 1)
        self.reads = 0
        self.error: GitHubError | None = None
        self.closed = 0

    def get_pull_request(self, repo: str, number: int) -> dict[str, Any]:
        assert (repo, number) == (REPO, self.pr["number"])
        self.reads += 1
        if self.error:
            raise self.error
        return self.pr

    def check_runs_for_ref(self, repo: str, ref: str) -> list[dict[str, Any]]:
        assert ref == self.pr["head"]["sha"]
        return self.checks

    def list_reviews(self, pr: Any) -> list[Review]:
        return self.reviews

    def merge_rules(self, repo: str, branch: str) -> tuple[list[str], int]:
        assert branch == "main"
        return self.rules

    def close(self) -> None:
        self.closed += 1


def _pr(number: int = 7, head: str = "abc123", **kw: Any) -> dict[str, Any]:
    return {
        "number": number,
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "state": "open",
        "draft": False,
        "merged": False,
        "head": {"sha": head, "ref": "scf/run-x"},
        "base": {"ref": "main"},
        "mergeable": True,
        "mergeable_state": "clean",
        **kw,
    }


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub(_pr())


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(agent_session: Session, github: FakeGitHub, clock: Clock) -> Iterator[TestClient]:
    agent_session.add(Workspace(id=OTHER_WS, name="Other", slug="other-388"))
    agent_session.commit()
    cache = StatusCache(clock=clock)
    app = create_app()
    app.dependency_overrides[get_db] = lambda: agent_session
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=uuid.uuid4(), workspace_id=TEST_WORKSPACE_ID, role=UserRole.VIEWER, scopes=["*"]
    )
    app.dependency_overrides[get_pull_request_client_factory] = lambda: (
        lambda _s, ws, repo: github if (ws, repo) == (TEST_WORKSPACE_ID, REPO) else None
    )
    app.dependency_overrides[get_pull_request_status_cache] = lambda: cache
    with TestClient(app) as tc:
        yield tc


def _run(
    session: Session,
    *,
    number: int | None = 7,
    head: str | None = "abc123",
    workspace_id: uuid.UUID = TEST_WORKSPACE_ID,
) -> uuid.UUID:
    artifacts: dict[str, Any] = {"head_commit": head}
    if number is not None:
        artifacts["pull_request"] = {"status": "opened", "number": number}
    run = AgentRun(
        workspace_id=workspace_id,
        status=RunStatus.SUCCEEDED,
        inputs={"context": {"repo_full_name": REPO}},
        output={"artifacts": artifacts},
    )
    session.add(run)
    session.commit()
    return run.id


def _get(client: TestClient, run_id: uuid.UUID) -> Any:
    return client.get(f"/agent/runs/{run_id}/pull-request")


def test_a_reader_sees_the_pull_request_state_checks_reviews_and_blocked_reason(
    client: TestClient, agent_session: Session, github: FakeGitHub
) -> None:
    resp = _get(client, _run(agent_session))
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "number": 7,
        "url": f"https://github.com/{REPO}/pull/7",
        "state": "open",
        "draft": False,
        "head_commit": "abc123",
        "checks": {"passed": 1, "failed": 1, "pending": 0, "failing": ["lint"]},
        "reviews": [{"reviewer": "rev", "state": "APPROVED"}],
        "mergeable_state": "clean",
        "blocked_reason": {"code": "checks_failing", "detail": "lint"},
        "stale": False,
    }
    assert github.closed == 1


def test_an_open_approval_request_for_the_run_holds_it(
    client: TestClient, agent_session: Session, github: FakeGitHub
) -> None:
    github.checks = [GREEN]
    run_id = _run(agent_session)
    agent_session.add(
        ApprovalRequest(
            workspace_id=TEST_WORKSPACE_ID,
            agent_run_id=run_id,
            gate=ApprovalGate.PR,
            status=ApprovalStatus.PENDING,
        )
    )
    agent_session.commit()
    assert _get(client, run_id).json()["blocked_reason"] == {
        "code": "scf_gate_held",
        "detail": None,
    }


def test_a_run_without_a_pull_request_is_404(client: TestClient, agent_session: Session) -> None:
    assert _get(client, _run(agent_session, number=None)).status_code == 404
    assert _get(client, uuid.uuid4()).status_code == 404


def test_another_workspaces_run_is_404_and_github_is_not_read(
    client: TestClient, agent_session: Session, github: FakeGitHub
) -> None:
    assert _get(client, _run(agent_session, workspace_id=OTHER_WS)).status_code == 404
    assert github.reads == 0


def test_an_answer_is_cached_for_its_head_until_the_ttl_passes(
    client: TestClient,
    agent_session: Session,
    github: FakeGitHub,
    clock: Clock,
) -> None:
    run_id = _run(agent_session)
    _get(client, run_id)
    clock.now += 29
    assert _get(client, run_id).status_code == 200
    assert github.reads == 1
    clock.now += 2
    _get(client, run_id)
    assert github.reads == 2
    # The run pushes a new head: read afresh within the TTL.
    run = agent_session.get(AgentRun, run_id)
    assert run is not None
    run.output = {"artifacts": {"head_commit": "def456", "pull_request": {"number": 7}}}
    agent_session.commit()
    _get(client, run_id)
    assert github.reads == 3


def test_a_github_error_serves_the_last_known_answer_marked_stale(
    client: TestClient, agent_session: Session, github: FakeGitHub, clock: Clock
) -> None:
    run_id = _run(agent_session)
    first = _get(client, run_id).json()
    clock.now += 3600
    github.error = GitHubError("rate limited", status_code=403)
    resp = _get(client, run_id)
    assert resp.status_code == 200
    assert resp.json() == {**first, "stale": True}


def test_a_github_error_with_nothing_cached_is_503(
    client: TestClient, agent_session: Session, github: FakeGitHub
) -> None:
    github.error = GitHubError("boom", status_code=502)
    assert _get(client, _run(agent_session)).status_code == 503


# --- the workspace's own read-only token (#186) -------------------------------------------


class FakeProvider:
    calls: ClassVar[list[dict[str, Any]]] = []
    expires_at = 2_000_000_000.0

    def __init__(self, **kw: Any) -> None:
        FakeProvider.calls.append(kw)

    def token(self) -> str:
        return "ghs_read_only"

    def close(self) -> None:
        pass


@pytest.fixture
def vault_service(monkeypatch: pytest.MonkeyPatch) -> AuthService:
    service = AuthService(secret_key=b"p" * 32)
    monkeypatch.setattr(prs, "get_auth_service", lambda: service)
    monkeypatch.setattr(prs, "InstallationTokenProvider", FakeProvider)
    FakeProvider.calls = []
    return service


def test_status_is_read_with_the_workspaces_own_app_narrowed_to_the_repo_and_audited(
    agent_session: Session, vault_service: AuthService
) -> None:
    vault_service.vault.put_secret(
        workspace_id=TEST_WORKSPACE_ID,
        name=WORKSPACE_SECRET_NAME,
        secret=json.dumps({"app_id": "1", "installation_id": "11", "private_key_pem": "pem"}),
        kind=APIKeyKind.INTEGRATION_TOKEN,
    )
    agent_session.add(
        RepositoryConnection(
            workspace_id=TEST_WORKSPACE_ID,
            provider=RepoProvider.GITHUB,
            name=REPO,
            repo_id=REPO,
            installation_id="22",
            is_active=True,
        )
    )
    agent_session.commit()
    gh = workspace_github_client(agent_session, TEST_WORKSPACE_ID, REPO)
    assert gh is not None
    gh.close()
    [call] = FakeProvider.calls
    assert call["installation_id"] == "22"
    assert call["repositories"] == ["api"]
    assert call["permissions"] == {"pull_requests": "read", "checks": "read"}
    audit = agent_session.scalars(
        select(AuditLog).where(AuditLog.action == "github.token_issued")
    ).one()
    assert audit.details["repository"] == REPO


def test_outside_development_a_workspace_without_an_app_reads_nothing(
    agent_session: Session, vault_service: AuthService, monkeypatch: pytest.MonkeyPatch
) -> None:
    # staging: outside development, without production's durable-store requirement
    monkeypatch.setenv("FORGE_ENVIRONMENT", "staging")
    monkeypatch.setenv("FORGE_GITHUB_APP_ID", "1")
    from scf_api.settings import get_settings

    get_settings.cache_clear()
    try:
        assert workspace_github_client(agent_session, TEST_WORKSPACE_ID, REPO) is None
    finally:
        get_settings.cache_clear()
    assert FakeProvider.calls == []
