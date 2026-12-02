"""The governed run reaches a repository host only through the code-host registry (#375)."""

from __future__ import annotations

import ast
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.crypto import FernetCipher
from scf_api.auth.vault import SecretVault
from scf_contracts import AgentObjective
from scf_contracts.enums import APIKeyKind
from scf_db.base import Base
from scf_db.models import RepositoryConnection, Workspace
from scf_db.models.enums import RepoProvider
from scf_integrations.code_hosts import CodeHostUnsupported
from scf_worker import code_hosts, dispatch, finalizer, temporal_services

WS = uuid.UUID("00000000-0000-0000-0000-0000000003a5")
REPO = "acme/app"


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    """A workspace that stored a credential and connected ``REPO`` from Bitbucket."""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    made = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with made() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.add(
            RepositoryConnection(
                workspace_id=WS, repo_id=REPO, name=REPO, provider=RepoProvider.BITBUCKET
            )
        )
        s.commit()
    vault = SecretVault(cipher=FernetCipher(b"r" * 32))
    vault.put_secret(
        workspace_id=WS, name="bitbucket-token", secret="t", kind=APIKeyKind.INTEGRATION_TOKEN
    )
    monkeypatch.setattr(finalizer, "_workspace_vault", lambda: vault)
    monkeypatch.setattr(finalizer, "create_session_factory", lambda: made)
    yield made
    engine.dispose()


def test_the_registry_returns_github_and_refuses_a_provider_with_none() -> None:
    assert code_hosts.code_host_for("github") is code_hosts.CODE_HOSTS["github"]
    for provider in ("gitlab", "bitbucket", "unknown"):
        with pytest.raises(CodeHostUnsupported) as caught:
            code_hosts.code_host_for(provider)
        assert caught.value.provider == provider


def test_dispatch_fails_closed_for_a_provider_with_no_code_host(
    factory: sessionmaker[Session], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FORGE_REPO_MIRRORS_DIR", str(tmp_path))
    objective = AgentObjective(
        objective="x", context={"workspace_id": str(WS), "repo_full_name": REPO}
    )
    with pytest.raises(
        dispatch.RepositoryUnavailable, match="no code host for provider 'bitbucket'"
    ):
        dispatch.resolve_run_repository(objective)


def test_the_merge_guard_reads_no_ci_for_a_provider_with_no_code_host(
    factory: sessionmaker[Session],
) -> None:
    with pytest.raises(CodeHostUnsupported):
        temporal_services.commit_ci(
            REPO, "a1" * 20, workspace_id=WS, run_id=uuid.uuid4(), session_factory=factory
        )


@pytest.mark.parametrize("module", [finalizer, dispatch, temporal_services])
def test_the_run_modules_build_no_github_client_url_or_header(module: object) -> None:
    """#375 criterion 4: GitHub's client, URLs and auth header live in its code host."""
    source = Path(str(getattr(module, "__file__", ""))).read_text()
    imported = {
        (node.module or "", alias.name)
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    assert not {m for m, _ in imported if m == "scf_integrations.github"}
    assert not {name for _, name in imported if name == "GitHubClient"}
    for marker in ("GitHubClient", "github.com", "x-access-token", "extraHeader", "AUTHORIZATION"):
        assert marker not in source, marker
