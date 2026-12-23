"""Register, list, change and remove repository connections (#372).

Role and cross-workspace refusal for every route also run in the enforcement matrix
(``tests/security``); this file covers what the routes store, ask GitHub and return.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session

from scf_api.auth.service import AuthService, get_auth_service
from scf_api.auth.vault import SecretVault
from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers.integration import get_repository_host_transport
from scf_api.services import repositories
from scf_api.services.repositories import RepositoryRefused, lookup_github
from scf_api.settings import Settings
from scf_contracts import UserRole
from scf_contracts.audit import AuditEvent
from scf_contracts.enums import APIKeyKind
from scf_db.base import Base
from scf_db.models import Workspace
from scf_db.models.connections import RepositoryConnection
from scf_db.models.profiles import PolicyProfile
from scf_integrations.github_auth import WORKSPACE_SECRET_NAME

WS = uuid.UUID("00000000-0000-0000-0000-0000000372a1")
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-0000000372b2")
ROUTE = "/integration/repositories"

#: Sets the process-wide App, as a deployment of the given environment.
EnvApp = Callable[[str], None]


class Sink:
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def emit(self, event: AuditEvent) -> None:
        self.events.append(event)


class GitHub:
    """GitHub's answers: the App's installation sees ``acme/api`` and nothing else."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path.removeprefix("/api/v3")  # an Enterprise host's prefix
        self.calls.append((request.method, path, body))
        routes = {
            ("GET", "/repos/acme/api/installation"): (200, {"id": 4242}),
            ("POST", "/app/installations/4242/access_tokens"): (
                201,
                {"token": "ghs_narrow", "expires_at": "2099-01-01T00:00:00Z"},
            ),
            ("GET", "/repos/acme/api"): (200, {"id": 99, "default_branch": "trunk"}),
            ("GET", "/app"): (200, {"id": 1}),
        }
        code, payload = routes.get((request.method, path), (404, {"message": "Nope"}))
        return httpx.Response(code, json=payload)


@pytest.fixture(scope="module")
def pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


@pytest.fixture
def sink() -> Sink:
    return Sink()


@pytest.fixture
def auth(sink: Sink, pem: str) -> AuthService:
    service = AuthService(secret_key=b"r" * 32, audit_sink=sink)
    service.vault.put_secret(
        workspace_id=WS,
        name=WORKSPACE_SECRET_NAME,
        secret=json.dumps({"app_id": "1", "installation_id": None, "private_key_pem": pem}),
        kind=APIKeyKind.INTEGRATION_TOKEN,
        provider="github",
    )
    return service


@pytest.fixture
def session() -> Iterator[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:
        s.add_all(
            [
                Workspace(id=WS, name="Repos", slug="repos-372"),
                Workspace(id=OTHER_WS, name="Other", slug="other-372"),
            ]
        )
        s.commit()
        yield s
    engine.dispose()


@pytest.fixture
def github() -> GitHub:
    return GitHub()


@pytest.fixture
def app(auth: AuthService, session: Session, github: GitHub) -> FastAPI:
    app = create_app()
    app.dependency_overrides[get_auth_service] = lambda: auth
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_repository_host_transport] = lambda: httpx.MockTransport(github)
    act_as(app, UserRole.ADMIN)
    return app


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


def act_as(app: FastAPI, role: UserRole, workspace_id: uuid.UUID = WS) -> None:
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=uuid.uuid4(), workspace_id=workspace_id, role=role, auth_method="test"
    )


def test_register_takes_the_installation_and_ids_from_github(
    client: TestClient, github: GitHub, sink: Sink, session: Session
) -> None:
    resp = client.post(ROUTE, json={"path": "acme/api", "installation_id": "666"})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["installation_id"] == "4242"  # GitHub's, not the caller's 666
    assert (body["repo_id"], body["default_branch"]) == ("99", "trunk")
    assert (body["provider"], body["host"], body["path"]) == ("github", "github.com", "acme/api")
    token_request = next(c for c in github.calls if c[0] == "POST")
    assert token_request[2] == {"repositories": ["api"], "permissions": {"metadata": "read"}}
    assert [e.action for e in sink.events] == ["repository.registered"]
    assert session.get(RepositoryConnection, uuid.UUID(body["id"])) is not None


def test_a_given_default_branch_is_kept(client: TestClient) -> None:
    resp = client.post(ROUTE, json={"path": "acme/api", "default_branch": "release"})
    assert resp.json()["default_branch"] == "release"


def test_workspace_documents_are_off_until_an_admin_turns_them_on(
    app: FastAPI, client: TestClient, sink: Sink
) -> None:
    made = client.post(ROUTE, json={"path": "acme/api"}).json()
    assert made["workspace_documents"] is False
    one = f"{ROUTE}/{made['id']}"

    for role in (UserRole.VIEWER, UserRole.MEMBER, UserRole.AGENT_RUNNER):
        act_as(app, role)
        assert client.patch(one, json={"workspace_documents": True}).status_code == 403
    act_as(app, UserRole.ADMIN)
    assert client.get(one).json()["workspace_documents"] is False

    assert client.patch(one, json={"workspace_documents": True}).status_code == 200
    # Another change leaves it as it is.
    assert client.patch(one, json={"default_branch": "x"}).json()["workspace_documents"] is True
    assert client.patch(one, json={"workspace_documents": False}).status_code == 200
    assert client.get(one).json()["workspace_documents"] is False

    changes = [e for e in sink.events if "workspace_documents" in e.details]
    assert [(e.action, e.details["workspace_documents"]) for e in changes] == [
        ("repository.updated", True),
        ("repository.updated", False),
    ]
    assert {str(e.target_id) for e in changes} == {made["id"]}


def test_registering_needs_the_admin_role(app: FastAPI, client: TestClient) -> None:
    act_as(app, UserRole.MEMBER)
    assert client.post(ROUTE, json={"path": "acme/api"}).status_code == 403


def test_a_repository_the_app_cannot_see_is_refused_and_not_stored(
    client: TestClient, session: Session
) -> None:
    resp = client.post(ROUTE, json={"path": "acme/hidden"})
    assert resp.status_code == 422
    assert "cannot see acme/hidden" in resp.json()["detail"]
    assert session.query(RepositoryConnection).count() == 0


@pytest.mark.parametrize(
    ("account", "fix"),
    [
        (
            {"login": "Acme", "type": "Organization"},
            "Add hidden under Repository access at "
            "https://github.com/organizations/acme/settings/installations/4242",
        ),
        (
            {"login": "acme", "type": "User"},
            "at https://github.com/settings/installations/4242",
        ),
        ({"login": "someone-else", "type": "User"}, "it is not installed on acme"),
    ],
    ids=["organization", "user", "other_account"],
)
def test_a_repository_the_app_cannot_see_names_the_fix(
    app: FastAPI, client: TestClient, account: dict[str, str], fix: str
) -> None:
    """#682: the refusal says where a person adds the repository to the installation."""

    class Installed(GitHub):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/app/installations":
                return httpx.Response(200, json=[{"id": 4242, "account": account}])
            return super().__call__(request)

    app.dependency_overrides[get_repository_host_transport] = lambda: httpx.MockTransport(
        Installed()
    )

    resp = client.post(ROUTE, json={"path": "acme/hidden"})

    assert resp.status_code == 422
    assert "cannot see acme/hidden" in resp.json()["detail"]
    assert fix in resp.json()["detail"]


@pytest.fixture
def env_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pem: str) -> Iterator[EnvApp]:
    """Set the process-wide ``SCF_GITHUB_*`` App, as a deployment of ``environment``."""
    from scf_api.settings import get_settings

    key = tmp_path / "github-app.pem"
    key.write_text(pem)

    def _set(environment: str) -> None:
        monkeypatch.setenv("SCF_ENVIRONMENT", environment)
        monkeypatch.setenv("SCF_GITHUB_APP_ID", "77")
        monkeypatch.setenv("SCF_GITHUB_APP_PRIVATE_KEY_PATH", str(key))
        get_settings.cache_clear()

    monkeypatch.delenv("SCF_GITHUB_APP_ID", raising=False)
    get_settings.cache_clear()
    yield _set
    get_settings.cache_clear()


def test_a_workspace_without_a_github_app_is_refused(
    app: FastAPI, client: TestClient, env_app: EnvApp
) -> None:
    act_as(app, UserRole.ADMIN, OTHER_WS)
    resp = client.post(ROUTE, json={"path": "acme/api"})
    assert resp.status_code == 422
    assert "no GitHub App" in resp.json()["detail"]


def test_development_registers_with_the_environment_app_when_the_workspace_has_none(
    app: FastAPI, client: TestClient, env_app: EnvApp
) -> None:
    """The App a development run falls back to registers the repository too (#599)."""
    env_app("development")
    act_as(app, UserRole.ADMIN, OTHER_WS)
    resp = client.post(ROUTE, json={"path": "acme/api"})
    assert resp.status_code == 201, resp.text


def test_outside_development_the_environment_app_never_registers(
    app: FastAPI, client: TestClient, env_app: EnvApp
) -> None:
    env_app("staging")
    act_as(app, UserRole.ADMIN, OTHER_WS)
    resp = client.post(ROUTE, json={"path": "acme/api"})
    assert resp.status_code == 422
    assert "no GitHub App" in resp.json()["detail"]


HEALTH = "/integration/github/health"


def test_health_probes_the_workspace_app_and_names_it(
    client: TestClient, github: GitHub, env_app: EnvApp
) -> None:
    env_app("development")  # the workspace's own App wins over the environment's
    body = client.get(HEALTH).json()
    assert body["healthy"] is True, body
    assert "the workspace's GitHub App" in body["message"]
    assert ("GET", "/app", None) in github.calls


def test_health_names_the_environment_app_development_falls_back_to(
    app: FastAPI, client: TestClient, env_app: EnvApp
) -> None:
    env_app("development")
    act_as(app, UserRole.VIEWER, OTHER_WS)
    body = client.get(HEALTH).json()
    assert body["healthy"] is True, body
    assert "SCF_GITHUB_*" in body["message"]


def test_health_says_the_environment_app_is_unused_outside_development(
    app: FastAPI, client: TestClient, env_app: EnvApp
) -> None:
    """The env App alone no longer reads as healthy where runs would not use it (#599)."""
    env_app("staging")
    act_as(app, UserRole.VIEWER, OTHER_WS)
    body = client.get(HEALTH).json()
    assert (body["healthy"], body["status"]) == (False, "not_configured")
    assert "PUT /integration/github/app-credentials" in body["message"]
    assert "only development" in body["message"]


def test_health_without_any_app_is_not_configured(
    app: FastAPI, client: TestClient, env_app: EnvApp
) -> None:
    act_as(app, UserRole.VIEWER, OTHER_WS)
    body = client.get(HEALTH).json()
    assert (body["healthy"], body["status"]) == (False, "not_configured")
    assert "SCF_GITHUB_APP_ID" not in body["message"]


def test_health_reports_an_app_github_refuses_without_its_key(
    app: FastAPI, client: TestClient, pem: str
) -> None:
    app.dependency_overrides[get_repository_host_transport] = lambda: httpx.MockTransport(
        lambda request: httpx.Response(401, json={"message": "Bad credentials"})
    )
    resp = client.get(HEALTH)
    body = resp.json()
    assert (body["healthy"], body["status"]) == (False, "error")
    assert "401" in body["message"]
    assert pem.splitlines()[1] not in resp.text


def test_a_provider_without_a_code_host_is_refused_by_name(client: TestClient) -> None:
    resp = client.post(ROUTE, json={"provider": "bitbucket", "path": "acme/api"})
    assert resp.status_code == 422
    assert "'bitbucket'" in resp.json()["detail"]


@pytest.mark.parametrize("path", ["acme", "acme/../admin", "acme/a b", "/acme/api"])
def test_a_malformed_path_is_refused(client: TestClient, path: str) -> None:
    assert client.post(ROUTE, json={"path": path}).status_code == 422


@pytest.mark.parametrize("path", ["acme/api?x=1", "acme/..", "acme/api#f", "acme/a%2Fb", "a/b/c"])
def test_the_lookup_refuses_a_path_github_cannot_name_before_any_request(path: str) -> None:
    github = GitHub()
    vault = cast(SecretVault, None)  # never reached: the path is refused first
    with pytest.raises(RepositoryRefused, match="owner/name"):
        lookup_github(vault, WS, "github.com", path, transport=httpx.MockTransport(github))
    assert github.calls == []


@pytest.mark.parametrize(
    "settings",
    [Settings(outbound_allowlist=["10.1.2.3"]), Settings(ssrf_allow_private=True)],
    ids=["allowlisted", "every private host"],
)
def test_a_private_host_is_reached_only_where_the_operator_allows_it(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    """#868: the allowlist reaches the check of the host's address."""
    body = {"host": "10.1.2.3", "path": "acme/api"}
    refused = client.post(ROUTE, json=body)
    assert (refused.status_code, refused.json()["detail"]) == (
        422,
        "host 10.1.2.3 is not a public address",
    )

    monkeypatch.setattr(repositories, "get_settings", lambda: settings)
    connected = client.post(ROUTE, json=body)
    assert (connected.status_code, connected.json()["host"]) == (201, "10.1.2.3")


def test_the_same_repository_twice_is_409(client: TestClient) -> None:
    assert client.post(ROUTE, json={"path": "acme/api"}).status_code == 201
    assert client.post(ROUTE, json={"path": "acme/api"}).status_code == 409


def test_list_and_get_stay_in_the_callers_workspace(app: FastAPI, client: TestClient) -> None:
    created = client.post(ROUTE, json={"path": "acme/api"}).json()
    act_as(app, UserRole.VIEWER)
    assert [r["id"] for r in client.get(ROUTE).json()] == [created["id"]]
    assert client.get(f"{ROUTE}/{created['id']}").json()["path"] == "acme/api"
    act_as(app, UserRole.ADMIN, OTHER_WS)
    assert client.get(ROUTE).json() == []
    assert client.get(f"{ROUTE}/{created['id']}").status_code == 404
    assert client.patch(f"{ROUTE}/{created['id']}", json={}).status_code == 404
    assert client.delete(f"{ROUTE}/{created['id']}").status_code == 404


def test_patch_changes_branch_profile_and_active_flag(
    client: TestClient, session: Session, sink: Sink
) -> None:
    created = client.post(ROUTE, json={"path": "acme/api"}).json()
    mine = PolicyProfile(workspace_id=WS, name="strict")
    theirs = PolicyProfile(workspace_id=OTHER_WS, name="theirs")
    session.add_all([mine, theirs])
    session.commit()
    url = f"{ROUTE}/{created['id']}"

    resp = client.patch(
        url, json={"default_branch": "dev", "policy_profile_id": str(mine.id), "is_active": False}
    )
    assert resp.status_code == 200, resp.text
    assert (resp.json()["default_branch"], resp.json()["is_active"]) == ("dev", False)
    assert resp.json()["policy_profile_id"] == str(mine.id)
    assert client.patch(url, json={"policy_profile_id": str(theirs.id)}).status_code == 404
    assert client.patch(url, json={"installation_id": "1"}).status_code == 422
    assert sink.events[-1].action == "repository.updated"


def test_delete_deactivates_and_keeps_the_row(client: TestClient, sink: Sink) -> None:
    created = client.post(ROUTE, json={"path": "acme/api"}).json()
    removed = client.delete(f"{ROUTE}/{created['id']}")
    assert removed.status_code == 200
    assert removed.json()["is_active"] is False
    assert client.get(f"{ROUTE}/{created['id']}").json()["is_active"] is False
    assert sink.events[-1].action == "repository.removed"
