"""Connecting a GitLab project (#376 criterion 2): the token is checked, then vaulted."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator

import httpx
import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.crypto import FernetCipher
from scf_api.auth.vault import SecretVault
from scf_api.security.ssrf import assert_safe_url
from scf_api.services import gitlab_repositories
from scf_api.services.gitlab_repositories import GitLabRefused, connect_gitlab
from scf_api.settings import Settings
from scf_db.base import Base
from scf_db.models import RepositoryConnection, Workspace
from scf_db.models.enums import RepoProvider
from scf_integrations.code_hosts.gitlab import secret_name

WS = uuid.UUID("00000000-0000-0000-0000-0000000003b6")
TOKEN = "glpat-" + "q" * 20
BASE = "https://gitlab.example.com"


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    monkeypatch.setattr(gitlab_repositories, "assert_safe_url", lambda url, **_: url)  # no DNS
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, expire_on_commit=False)() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.commit()
        yield s
    engine.dispose()


def _gitlab(status: int) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.raw_path.decode() == "/api/v4/projects/acme%2Fapp"
        assert request.headers["private-token"] == TOKEN
        if status != 200:
            return httpx.Response(status, json={"message": "403 Forbidden"})
        return httpx.Response(200, json={"id": 4242, "default_branch": "trunk"})

    return httpx.MockTransport(handler)


def test_a_gitlab_connection_keeps_its_token_in_the_vault_and_its_numeric_project_id(
    session: Session,
) -> None:
    vault = SecretVault(cipher=FernetCipher(b"g" * 32))

    row = connect_gitlab(
        session, vault, WS, path="acme/app", token=TOKEN, base_url=BASE, transport=_gitlab(200)
    )

    assert (row.provider, row.name, row.repo_id, row.default_branch) == (
        RepoProvider.GITLAB,
        "acme/app",
        "4242",
        "trunk",
    )
    columns = {c.name: getattr(row, c.name) for c in RepositoryConnection.__table__.columns}
    assert TOKEN not in json.dumps(columns, default=str) and TOKEN not in repr(row)
    [stored] = vault.list_secrets(WS)
    assert stored.name == secret_name(row.id)
    assert json.loads(vault.get_secret(WS, stored.id)) == {"base_url": BASE, "token": TOKEN}


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_token_that_cannot_read_the_project_is_refused_and_nothing_is_stored(
    session: Session, status: int
) -> None:
    vault = SecretVault(cipher=FernetCipher(b"g" * 32))

    with pytest.raises(GitLabRefused) as caught:
        connect_gitlab(
            session,
            vault,
            WS,
            path="acme/app",
            token=TOKEN,
            base_url=BASE,
            transport=_gitlab(status),
        )

    assert TOKEN not in str(caught.value)
    assert session.scalars(select(RepositoryConnection)).all() == []
    assert vault.list_secrets(WS) == []


@pytest.mark.parametrize(
    ("path", "base_url"),
    [("acme", BASE), ("acme/../x", BASE), ("acme/app", "http://gitlab.example.com")],
)
def test_a_bad_path_or_plain_http_instance_is_refused(
    session: Session, path: str, base_url: str
) -> None:
    vault = SecretVault(cipher=FernetCipher(b"g" * 32))
    with pytest.raises(GitLabRefused):
        connect_gitlab(session, vault, WS, path=path, token=TOKEN, base_url=base_url)


@pytest.mark.parametrize(
    "settings",
    [Settings(outbound_allowlist=["10.1.2.3"]), Settings(ssrf_allow_private=True)],
    ids=["allowlisted", "every private host"],
)
def test_a_private_instance_is_connected_only_where_the_operator_allows_it(
    session: Session, monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    """#868: the allowlist reaches the check of the instance's address."""
    monkeypatch.setattr(gitlab_repositories, "assert_safe_url", assert_safe_url)

    def connect() -> RepositoryConnection:
        vault = SecretVault(cipher=FernetCipher(b"g" * 32))
        base_url = "https://10.1.2.3"
        transport = _gitlab(200)
        return connect_gitlab(
            session, vault, WS, path="acme/app", token=TOKEN, base_url=base_url, transport=transport
        )

    with pytest.raises(GitLabRefused, match="not a public address"):
        connect()
    monkeypatch.setattr(gitlab_repositories, "get_settings", lambda: settings)
    assert connect().repo_id == "4242"
