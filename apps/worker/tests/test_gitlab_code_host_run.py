"""A GitLab connection's run: its vaulted token reaches git through env alone (#376)."""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.crypto import FernetCipher
from scf_api.auth.vault import SecretVault
from scf_contracts import AgentObjective
from scf_contracts.enums import APIKeyKind
from scf_db.base import Base
from scf_db.models import RepositoryConnection, Workspace
from scf_db.models.enums import RepoProvider
from scf_integrations.code_hosts.gitlab import GitLabCodeHost, GitLabError, secret_name
from scf_worker import code_hosts, dispatch, finalizer
from scf_worker.dispatch import RepositoryUnavailable

WS = uuid.UUID("00000000-0000-0000-0000-0000000003b7")
REPO = "acme/app"
TOKEN = "glpat-" + "w" * 20


@pytest.fixture(autouse=True)
def address(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What every name resolves to."""
    ips = ["93.184.216.34"]

    def lookup(*_a: object, **_k: object) -> list[object]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, 0)) for ip in ips]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    return ips


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    """A workspace whose ``REPO`` is GitLab project 42, its token in the vault."""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    made = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    vault = SecretVault(cipher=FernetCipher(b"l" * 32))
    with made() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        row = RepositoryConnection(
            workspace_id=WS, provider=RepoProvider.GITLAB, repo_id="42", name=REPO
        )
        s.add(row)
        s.commit()
        vault.put_secret(
            workspace_id=WS,
            name=secret_name(row.id),
            secret=json.dumps({"base_url": "https://gitlab.example.com", "token": TOKEN}),
            kind=APIKeyKind.INTEGRATION_TOKEN,
        )
    monkeypatch.setattr(finalizer, "_workspace_vault", lambda: vault)
    monkeypatch.setattr(finalizer, "create_session_factory", lambda: made)
    yield made
    engine.dispose()


def _gitlab(request: httpx.Request) -> httpx.Response:
    if request.method == "GET":
        return httpx.Response(200, json=[])
    body = json.loads(request.content)
    return httpx.Response(
        201,
        json={"iid": 1, "web_url": "https://gitlab.example.com/acme/app/-/merge_requests/1"}
        | {"state": "opened", "source_branch": body["source_branch"], "target_branch": "main"},
    )


def test_gitlab_is_registered_and_built_from_the_connection_and_vault(
    factory: sessionmaker[Session],
) -> None:
    """Criterion 1."""
    assert code_hosts.code_host_for("gitlab") is code_hosts.CODE_HOSTS["gitlab"]
    host = code_hosts.run_code_host(WS, REPO, session_factory=factory)
    assert isinstance(host, GitLabCodeHost)
    assert (host.credentials.project_id, host.credentials.base_url) == (
        "42",
        "https://gitlab.example.com",
    )


def test_clone_and_push_never_put_the_token_in_argv_a_remote_url_the_env_or_a_log(
    factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Criterion 3: every recorded git invocation is scanned for the token."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(tmp_path))
    calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kw: calls.append((argv, kw["env"])) or subprocess.CompletedProcess(argv, 0),
    )
    objective = AgentObjective(
        objective="x", context={"workspace_id": str(WS), "repo_full_name": REPO}
    )

    dispatch.resolve_run_repository(objective)
    host = code_hosts.run_code_host(
        WS, REPO, session_factory=factory, transport=httpx.MockTransport(_gitlab)
    )
    assert host is not None
    pr = finalizer.push_and_open_pr(
        repo_path=tmp_path,
        branch="scf/run-1",
        repo_full_name=REPO,
        base_branch="main",
        title="t",
        body="b",
        host=host,
        workspace_id=WS,
        reuse_existing=True,
    )

    assert pr.number == 1
    assert [argv[3] for argv, _ in calls] == ["clone", "push"]
    for argv, env in calls:
        assert "https://gitlab.example.com/acme/app.git" in argv
        assert TOKEN not in " ".join(argv)
        assert TOKEN not in json.dumps(env), "only the encoded auth header, never the token"
        assert "GIT_CONFIG_VALUE_0" in env
        config = [env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))]
        assert config[1:] == ["false", "gitlab.example.com:443:93.184.216.34"], "pinned"
    assert TOKEN not in json.dumps(dict(os.environ)) and "GIT_CONFIG_VALUE_0" not in os.environ
    assert TOKEN not in caplog.text


def test_a_gitlab_connection_without_its_vaulted_token_has_no_host(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    other = SecretVault(cipher=FernetCipher(b"o" * 32))
    other.put_secret(workspace_id=WS, name="x", secret="y", kind=APIKeyKind.INTEGRATION_TOKEN)
    monkeypatch.setattr(finalizer, "_workspace_vault", lambda: other)
    assert code_hosts.run_code_host(WS, REPO, session_factory=factory) is None


def test_a_server_that_moved_to_a_private_address_is_reached_by_no_step_of_a_run(
    factory: sessionmaker[Session],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    address: list[str],
) -> None:
    """The address was public when the project was connected; every request asks again."""
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(tmp_path))
    reached: list[object] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **_k: reached.append(a))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _s, r: reached.append(r))
    address[:] = ["10.0.0.5"]
    host = code_hosts.run_code_host(WS, REPO, session_factory=factory)
    assert host is not None

    with pytest.raises(GitLabError, match="not a public address"):
        dispatch.run_mirror(WS, REPO, uuid.uuid4())
    with pytest.raises(GitLabError, match="not a public address"):
        host.find_pr(REPO, "scf/run-1", token=TOKEN)
    with pytest.raises(GitLabError, match="not a public address"):
        finalizer.push_branch(
            repo_path=tmp_path, branch="b", repo_full_name=REPO, workspace_id=WS, host=host
        )
    assert reached == []


def test_a_gitlab_repository_never_falls_back_to_the_workspaces_github_app(
    factory: sessionmaker[Session],
) -> None:
    """Also once deactivated, while a run may still be going: GitHub's is another one."""
    app = {"app_id": "1", "installation_id": "2", "private_key_pem": "k"}
    finalizer._workspace_vault().put_secret(
        workspace_id=WS,
        name=finalizer.WORKSPACE_SECRET_NAME,
        secret=json.dumps(app),
        kind=APIKeyKind.INTEGRATION_TOKEN,
    )
    assert finalizer.workspace_credentials(WS, "acme/other") is not None
    assert finalizer.workspace_credentials(WS, REPO) is None
    with factory() as s:
        s.scalars(select(RepositoryConnection)).one().is_active = False
        s.commit()
    assert code_hosts.run_code_host(WS, REPO, session_factory=factory) is None


def test_a_path_on_two_servers_has_no_code_host(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        s.add(RepositoryConnection(workspace_id=WS, repo_id="1", name=REPO))
        s.commit()
    with pytest.raises(RepositoryUnavailable, match="Deactivate all but one"):
        dispatch.run_mirror(WS, REPO, uuid.uuid4())
