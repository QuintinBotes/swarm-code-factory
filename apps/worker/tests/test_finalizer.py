"""Run finalizer (spec G §4): scoped token, no token in argv, honest outcomes."""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import sessionmaker

from scf_contracts import AgentObjective, AgentRunResult, PullRequest, RepoTarget, RunStatus
from scf_db.base import Base
from scf_integrations.errors import GitHubError
from scf_worker import agent_runner as agent_runner_module
from scf_worker import finalizer as finalizer_module
from scf_worker.finalizer import (
    RUN_TOKEN_PERMISSIONS,
    GitHubAppCredentials,
    git_push,
    push_and_open_pr,
    push_branch,
)

TOKEN = "ghs_" + "t" * 36


@pytest.fixture(scope="module")
def pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "clone"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "a.txt").write_text("a\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    _git(root, "checkout", "-q", "-b", "scf/run-1")
    (root / "b.txt").write_text("b\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "change")
    _git(root, "checkout", "-q", "main")
    return root


def test_push_and_open_pr_mints_a_one_repo_token_and_opens_the_pr(repo: Path, pem: str) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": TOKEN, "expires_at": "2099-01-01T00:00:00Z"})
        if request.url.path == "/repos/acme/widgets/pulls":
            return httpx.Response(
                201,
                json={
                    "number": 7,
                    "html_url": "https://github.com/acme/widgets/pull/7",
                    "state": "open",
                    "head": {"ref": "scf/run-1", "sha": "abc"},
                    "base": {"ref": "main"},
                    "title": "t",
                },
            )
        return httpx.Response(404)

    pushed: list[tuple[Path, str, str, str]] = []
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    pr = push_and_open_pr(
        repo_path=repo,
        branch="scf/run-1",
        repo_full_name="acme/widgets",
        base_branch="main",
        title="Add b",
        body="body",
        credentials=GitHubAppCredentials(app_id="1", installation_id="2", private_key_pem=pem),
        workspace_id=uuid.uuid4(),
        session_factory=sessionmaker(bind=engine),
        transport=httpx.MockTransport(handler),
        push=lambda *args: pushed.append(args),
    )

    mint = json.loads(seen[0].content)
    assert mint == {"repositories": ["widgets"], "permissions": RUN_TOKEN_PERMISSIONS}
    assert pushed == [(repo, "scf/run-1", "https://github.com/acme/widgets.git", TOKEN)]
    opened = json.loads(seen[1].content)
    assert (opened["head"], opened["base"]) == ("scf/run-1", "main")
    assert seen[1].headers["authorization"] == f"Bearer {TOKEN}"
    assert pr.number == 7


def test_git_push_keeps_the_token_out_of_argv(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        finalizer_module.subprocess,
        "run",
        lambda argv, **kw: calls.append((argv, kw["env"])),
    )
    git_push(repo, "scf/run-1", "https://github.com/acme/widgets.git", TOKEN)
    ((argv, env),) = calls
    assert TOKEN not in " ".join(argv)
    assert "core.hooksPath=/dev/null" in argv and "--no-verify" in argv
    assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader"
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_git_push_really_pushes_the_branch(repo: Path, tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    git_push(repo, "scf/run-1", str(remote), TOKEN)
    assert _git(remote, "rev-parse", "scf/run-1") == _git(repo, "rev-parse", "scf/run-1")


def test_credentials_repr_never_shows_the_key(pem: str) -> None:
    creds = GitHubAppCredentials(app_id="1", installation_id="2", private_key_pem=pem)
    assert "PRIVATE" not in repr(creds)


def test_credentials_from_env_require_all_three(tmp_path: Path, pem: str) -> None:
    key = tmp_path / "app.pem"
    key.write_text(pem)
    env = {
        "SCF_GITHUB_APP_ID": "1",
        "SCF_GITHUB_INSTALLATION_ID": "2",
        "SCF_GITHUB_APP_PRIVATE_KEY_PATH": str(key),
    }
    assert GitHubAppCredentials.from_env(env) is not None
    assert GitHubAppCredentials.from_env({**env, "SCF_GITHUB_APP_ID": ""}) is None
    missing_key = {**env, "SCF_GITHUB_APP_PRIVATE_KEY_PATH": str(tmp_path / "x")}
    assert GitHubAppCredentials.from_env(missing_key) is None


@pytest.fixture(autouse=True)
def database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Delivery asks it whether the repository is on GitLab."""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    monkeypatch.setattr(finalizer_module, "create_session_factory", lambda: sessionmaker(engine))


def _objective(repo: Path) -> AgentObjective:
    return AgentObjective(
        objective="Add b",
        key="TASK-9",
        context={
            "repo_path": str(repo),
            "repo_full_name": "acme/widgets",
            "workspace_id": str(uuid.uuid4()),
        },
    )


def _succeeded() -> AgentRunResult:
    return AgentRunResult(status=RunStatus.SUCCEEDED, output="done")


def test_finalize_without_credentials_reports_not_configured(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(GitHubAppCredentials, "from_env", classmethod(lambda cls: None))
    result = _succeeded()
    agent_runner_module._finalize(_objective(repo), result, branch="scf/run-1", run_id=uuid.uuid4())
    assert result.artifacts["pull_request"] == {"status": "not_configured"}
    assert result.status == RunStatus.SUCCEEDED


def test_finalize_without_commits_opens_nothing(repo: Path) -> None:
    _git(repo, "branch", "scf/empty", "main")
    result = _succeeded()
    agent_runner_module._finalize(_objective(repo), result, branch="scf/empty", run_id=uuid.uuid4())
    assert result.artifacts["pull_request"] == {"status": "no_changes"}


def test_finalize_opens_the_pr(repo: Path, monkeypatch: pytest.MonkeyPatch, pem: str) -> None:
    creds = GitHubAppCredentials(app_id="1", installation_id="2", private_key_pem=pem)
    monkeypatch.setattr(GitHubAppCredentials, "from_env", classmethod(lambda cls: creds))
    captured: dict[str, Any] = {}

    def fake_open(**kwargs: Any) -> PullRequest:
        captured.update(kwargs)
        return PullRequest(
            repo="acme/widgets", number=7, url="https://github.com/acme/widgets/pull/7"
        )

    monkeypatch.setattr(agent_runner_module, "push_and_open_pr", fake_open)
    run_id = uuid.uuid4()
    result = _succeeded()
    agent_runner_module._finalize(_objective(repo), result, branch="scf/run-1", run_id=run_id)
    assert result.artifacts["pull_request"] == {
        "status": "opened",
        "number": 7,
        "url": "https://github.com/acme/widgets/pull/7",
    }
    assert captured["title"] == "TASK-9: Add b"
    assert str(run_id) in captured["body"] and "human approval" in captured["body"]


def test_finalize_failure_fails_the_run_and_redacts(
    repo: Path, monkeypatch: pytest.MonkeyPatch, pem: str
) -> None:
    creds = GitHubAppCredentials(app_id="1", installation_id="2", private_key_pem=pem)
    monkeypatch.setattr(GitHubAppCredentials, "from_env", classmethod(lambda cls: creds))

    def boom(**_: Any) -> PullRequest:
        raise RuntimeError(f"push rejected for {TOKEN}")

    monkeypatch.setattr(agent_runner_module, "push_and_open_pr", boom)
    result = _succeeded()
    agent_runner_module._finalize(_objective(repo), result, branch="scf/run-1", run_id=uuid.uuid4())
    assert result.status == RunStatus.FAILED
    assert result.artifacts["pull_request"]["status"] == "failed"
    assert TOKEN not in (result.error or "") and TOKEN not in str(result.artifacts)


def _branch_only(repo: Path) -> AgentObjective:
    objective = _objective(repo)
    return objective.model_copy(
        update={"repo_targets": [RepoTarget(repo="acme/widgets", delivery="branch")]}
    )


def test_a_target_defaults_to_delivering_a_pull_request() -> None:
    assert RepoTarget(repo="acme/widgets").delivery == "pull_request"
    with pytest.raises(ValueError):
        RepoTarget(repo="acme/widgets", delivery="merge")


def test_branch_delivery_pushes_the_branch_and_opens_no_pr(
    repo: Path, monkeypatch: pytest.MonkeyPatch, pem: str
) -> None:
    creds = GitHubAppCredentials(app_id="1", installation_id="2", private_key_pem=pem)
    monkeypatch.setattr(GitHubAppCredentials, "from_env", classmethod(lambda cls: creds))
    monkeypatch.setattr(agent_runner_module, "push_and_open_pr", _never_open)
    pushed: dict[str, Any] = {}
    monkeypatch.setattr(agent_runner_module, "push_branch", lambda **kw: pushed.update(kw))
    result = _succeeded()
    result.artifacts["head_commit"] = "abc123"

    agent_runner_module._finalize(
        _branch_only(repo), result, branch="scf/run-1", run_id=uuid.uuid4()
    )

    assert result.status == RunStatus.SUCCEEDED
    assert result.artifacts["delivery"] == {
        "mode": "branch",
        "branch": "scf/run-1",
        "commit": "abc123",
        "status": "pushed",
    }
    assert "pull_request" not in result.artifacts
    assert (pushed["branch"], pushed["repo_full_name"]) == ("scf/run-1", "acme/widgets")


def test_branch_delivery_without_credentials_keeps_the_run_and_says_so(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(GitHubAppCredentials, "from_env", classmethod(lambda cls: None))
    result = _succeeded()

    agent_runner_module._finalize(
        _branch_only(repo), result, branch="scf/run-1", run_id=uuid.uuid4()
    )

    assert result.status == RunStatus.SUCCEEDED
    assert result.artifacts["delivery"]["status"] == "not_configured"


def test_a_failed_branch_push_fails_the_run_and_redacts(
    repo: Path, monkeypatch: pytest.MonkeyPatch, pem: str
) -> None:
    creds = GitHubAppCredentials(app_id="1", installation_id="2", private_key_pem=pem)
    monkeypatch.setattr(GitHubAppCredentials, "from_env", classmethod(lambda cls: creds))

    def boom(**_: Any) -> None:
        raise RuntimeError(f"push rejected for {TOKEN}")

    monkeypatch.setattr(agent_runner_module, "push_branch", boom)
    result = _succeeded()

    agent_runner_module._finalize(
        _branch_only(repo), result, branch="scf/run-1", run_id=uuid.uuid4()
    )

    assert result.status == RunStatus.FAILED
    assert result.artifacts["delivery"]["status"] == "failed"
    assert TOKEN not in (result.error or "") and TOKEN not in str(result.artifacts)


def test_push_branch_mints_a_contents_only_token_and_pushes(repo: Path, pem: str) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"token": TOKEN, "expires_at": "2099-01-01T00:00:00Z"})

    pushed: list[tuple[Any, ...]] = []
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    push_branch(
        repo_path=repo,
        branch="scf/run-1",
        repo_full_name="acme/widgets",
        workspace_id=uuid.uuid4(),
        credentials=GitHubAppCredentials(app_id="1", installation_id="2", private_key_pem=pem),
        session_factory=sessionmaker(bind=engine),
        transport=httpx.MockTransport(handler),
        push=lambda *args: pushed.append(args),
    )

    assert len(seen) == 1  # the mint, and no pull request call
    assert json.loads(seen[0].content)["permissions"] == {"contents": "write"}
    assert pushed == [(repo, "scf/run-1", "https://github.com/acme/widgets.git", TOKEN)]


@pytest.mark.parametrize("status", [404, 422])
def test_a_mint_the_installation_refuses_names_the_fix(pem: str, status: int) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"message": "not accessible to the installation."})

    creds = GitHubAppCredentials(app_id="1", installation_id="42", private_key_pem=pem)
    with pytest.raises(GitHubError) as caught:
        finalizer_module.mint_token(
            creds,
            "acme/widgets",
            {"contents": "read"},
            workspace_id=uuid.uuid4(),
            transport=httpx.MockTransport(handler),
        )

    message = str(caught.value)
    assert caught.value.status_code == status
    assert "not accessible to the installation. The workspace's" in message
    assert "https://github.com/settings/installations/42" in message
    assert "https://github.com/organizations/acme/settings/installations/42" in message


def test_any_other_mint_failure_is_raised_unchanged(pem: str) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Bad credentials"})

    creds = GitHubAppCredentials(app_id="1", installation_id="42", private_key_pem=pem)
    with pytest.raises(GitHubError, match=r"^GitHub API error 401: Bad credentials$"):
        finalizer_module.mint_token(
            creds,
            "acme/widgets",
            {"contents": "read"},
            workspace_id=uuid.uuid4(),
            transport=httpx.MockTransport(handler),
        )


# --------------------------------------------------------------------------- #
# Ungoverned runs (#277)                                                      #
# --------------------------------------------------------------------------- #


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch) -> Any:
    from scf_api.settings import DURABLE_STORE_BACKENDS, get_settings

    def _set(name: str, backend: str = "postgres_fsm") -> None:
        monkeypatch.setenv("SCF_ENVIRONMENT", name)
        if name == "production":  # production refuses in-memory stores at load (#366)
            for store in DURABLE_STORE_BACKENDS:
                monkeypatch.setenv(f"SCF_{store.upper()}", "db")
            monkeypatch.setenv("SCF_SPEC_ROOT", "/srv/scf/specs")
        monkeypatch.setenv("WORKFLOW_ENGINE_BACKEND", backend)
        get_settings.cache_clear()

    yield _set
    get_settings.cache_clear()


def _never_open(**_: Any) -> PullRequest:
    raise AssertionError("an ungoverned run must not be delivered here")


@pytest.mark.parametrize(
    ("name", "backend"),
    [("development", "temporal"), ("production", "temporal"), ("production", "postgres_fsm")],
)
def test_the_finalizer_delivers_no_run_without_a_workflow_run_unless_in_development(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    pem: str,
    environment: Any,
    name: str,
    backend: str,
) -> None:
    """Criterion 1 (FR-007): with the durable engine selected, a run with no
    workflow run is never delivered; outside development, never either."""
    environment(name, backend)
    creds = GitHubAppCredentials(app_id="1", installation_id="2", private_key_pem=pem)
    monkeypatch.setattr(GitHubAppCredentials, "from_env", classmethod(lambda cls: creds))
    monkeypatch.setattr(agent_runner_module, "push_and_open_pr", _never_open)
    result = _succeeded()

    agent_runner_module._finalize(_objective(repo), result, branch="scf/run-1", run_id=uuid.uuid4())

    assert result.artifacts["pull_request"] == {"status": "ungoverned_refused"}
    assert result.status == RunStatus.SUCCEEDED


def test_a_development_run_without_the_durable_engine_is_delivered_labelled_ungoverned(
    repo: Path, monkeypatch: pytest.MonkeyPatch, pem: str, environment: Any
) -> None:
    """Criterion 3: development with postgres_fsm keeps the direct path, and the
    pull request says the run was ungoverned."""
    environment("development")
    creds = GitHubAppCredentials(app_id="1", installation_id="2", private_key_pem=pem)
    monkeypatch.setattr(GitHubAppCredentials, "from_env", classmethod(lambda cls: creds))
    captured: dict[str, Any] = {}

    def fake_open(**kwargs: Any) -> PullRequest:
        captured.update(kwargs)
        return PullRequest(repo="acme/widgets", number=8, url="https://github.com/x/y/pull/8")

    monkeypatch.setattr(agent_runner_module, "push_and_open_pr", fake_open)
    result = _succeeded()

    agent_runner_module._finalize(_objective(repo), result, branch="scf/run-1", run_id=uuid.uuid4())

    assert result.artifacts["pull_request"]["status"] == "opened"
    assert "ungoverned" in captured["body"].lower()
