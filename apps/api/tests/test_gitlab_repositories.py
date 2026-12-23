"""Connecting a GitLab project through the API (#376, #1082): the token is checked, then vaulted."""

from __future__ import annotations

import json
import logging
import socket
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session

from scf_api.auth.service import AuthService, get_auth_service
from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers.integration import get_github_client, get_repository_host_transport
from scf_api.services import board_transport, repositories
from scf_api.services.agent_dispatch import refuse_other_github_server
from scf_api.services.pull_request_status import workspace_github_client
from scf_api.settings import Settings
from scf_contracts import UserRole
from scf_contracts.audit import AuditEvent
from scf_db.base import Base
from scf_db.models import RepositoryConnection, Workspace
from scf_db.models.enums import RepoProvider
from scf_integrations.code_hosts import RepositoryOnTwoHosts
from scf_integrations.code_hosts.gitlab import secret_name

WS = uuid.UUID("00000000-0000-0000-0000-0000000003b6")
ROUTE = "/integration/repositories"
TOKEN = "glpat-" + "q" * 20
NEW_TOKEN = "glpat-" + "n" * 20
BASE = "https://gitlab.example.com"
BODY = {"provider": "gitlab", "path": "acme/app", "token": TOKEN, "base_url": BASE}


class Sink:
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def emit(self, event: AuditEvent) -> None:
        self.events.append(event)


class GitLab:
    """The server's answer to a project lookup, which tries to give the token back."""

    def __init__(self) -> None:
        self.status = 200
        self.project_id = 4242
        self.seen: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        token = request.headers["private-token"]
        self.seen.append((f"{request.headers['host']}{request.url.raw_path.decode()}", token))
        if self.status != 200:
            return httpx.Response(self.status, json={"message": f"no: {token}"})
        return httpx.Response(200, json={"id": self.project_id, "default_branch": "trunk"})


@pytest.fixture
def addresses(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """The answers each name gets, one per lookup, the last one for good; public unless set."""
    answers: dict[str, list[str]] = {}

    def lookup(host: str, *_a: Any, **_k: Any) -> list[Any]:
        ips = answers.get(host, ["93.184.216.34"])
        ip = ips.pop(0) if len(ips) > 1 else ips[0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    return answers


@pytest.fixture
def session() -> Iterator[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.commit()
        yield s
    engine.dispose()


@pytest.fixture
def sink() -> Sink:
    return Sink()


@pytest.fixture
def auth(sink: Sink) -> AuthService:
    return AuthService(secret_key=b"g" * 32, audit_sink=sink)


@pytest.fixture
def gitlab() -> GitLab:
    return GitLab()


@pytest.fixture
def app(
    auth: AuthService, session: Session, gitlab: GitLab, addresses: dict[str, list[str]]
) -> FastAPI:
    app = create_app()
    app.dependency_overrides[get_auth_service] = lambda: auth
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_repository_host_transport] = lambda: httpx.MockTransport(gitlab)
    act_as(app, UserRole.ADMIN)
    return app


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def act_as(app: FastAPI, role: UserRole) -> None:
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=uuid.uuid4(), workspace_id=WS, role=role, auth_method="test"
    )


def stored(auth: AuthService) -> list[Any]:
    vault = auth.vault
    return [json.loads(vault.get_secret(WS, s.id)) for s in vault.list_secrets(WS)]


def nothing_stored(auth: AuthService, session: Session, sink: Sink) -> bool:
    session.expire_all()
    rows = session.scalars(select(RepositoryConnection)).all()
    return not rows and not auth.vault.list_secrets(WS) and not sink.events


def test_a_project_is_connected_with_its_token_in_the_vault_alone(
    client: TestClient, auth: AuthService, session: Session, sink: Sink
) -> None:
    resp = client.post(ROUTE, json=BODY)

    assert resp.status_code == 201, resp.text
    made = resp.json()
    assert (made["provider"], made["host"], made["path"]) == (
        "gitlab",
        "gitlab.example.com",
        "acme/app",
    )
    assert (made["repo_id"], made["default_branch"]) == ("4242", "trunk")
    [secret] = auth.vault.list_secrets(WS)
    assert secret.name == secret_name(made["id"])
    assert stored(auth) == [{"base_url": BASE, "token": TOKEN}]
    row = session.get(RepositoryConnection, uuid.UUID(made["id"]))
    columns = {c.name: getattr(row, c.name) for c in RepositoryConnection.__table__.columns}
    assert TOKEN not in json.dumps(columns, default=str) and TOKEN not in repr(row)
    assert [e.action for e in sink.events] == ["repository.registered"]


def test_without_an_address_it_is_a_project_on_gitlab_com(
    client: TestClient, gitlab: GitLab
) -> None:
    body = {k: v for k, v in BODY.items() if k != "base_url"}
    assert client.post(ROUTE, json=body).json()["host"] == "gitlab.com"
    assert gitlab.seen == [("gitlab.com/api/v4/projects/acme%2Fapp", TOKEN)]


def test_the_token_is_in_no_response_log_or_audit_record(
    client: TestClient,
    auth: AuthService,
    gitlab: GitLab,
    sink: Sink,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    answers = [client.post(ROUTE, json=BODY)]
    one = f"{ROUTE}/{answers[0].json()['id']}"
    answers += [
        client.post(ROUTE, json=BODY),  # 409
        client.patch(one, json={"token": NEW_TOKEN}),
        client.get(one),
        client.get(ROUTE),
        client.post(ROUTE, json={**BODY, "path": "x"}),
        client.post(ROUTE, json={**BODY, "token": f"{TOKEN} é\n"}),
        client.post(ROUTE, json={**BODY, "token": [TOKEN]}),
        client.post(ROUTE, json={**BODY, "provider": "github"}),
        client.patch(one, json={"token": f"{TOKEN}\n"}),
        client.patch(one, json={"tokn": TOKEN}),
    ]
    for gitlab.status in (302, 401, 403, 404, 400, 500):
        answers.append(client.post(ROUTE, json={**BODY, "path": "acme/other"}))
        answers.append(client.patch(one, json={"token": TOKEN}))
    answers.append(client.delete(one))

    assert [r.status_code for r in answers[:11]] == [201, 409, 200, 200, 200] + [422] * 6
    assert {r.status_code for r in answers[11:-1]} == {422}
    said = "".join(r.text for r in answers)
    said += "".join(s.model_dump_json() for s in auth.vault.list_secrets(WS))
    said += caplog.text + "".join(str(vars(r)) for r in caplog.records)
    said += "".join(e.model_dump_json() for e in sink.events)
    assert TOKEN not in said and NEW_TOKEN not in said
    # Left out, and not only masked by the audit log's redactor.
    assert [e.details for e in sink.events[1:]] == [{"token_replaced": True}, {"is_active": False}]


@pytest.mark.parametrize("status", [302, 401, 403, 404, 500])
def test_a_token_that_cannot_read_the_project_is_refused_and_nothing_is_stored(
    client: TestClient,
    gitlab: GitLab,
    auth: AuthService,
    session: Session,
    sink: Sink,
    status: int,
) -> None:
    gitlab.status = status
    resp = client.post(ROUTE, json=BODY)
    assert resp.status_code == 422
    assert str(status) in resp.json()["detail"] and BASE in resp.json()["detail"]
    assert nothing_stored(auth, session, sink)


def test_a_server_that_is_no_gitlab_or_cannot_be_reached_is_refused_by_name(
    app: FastAPI, client: TestClient, auth: AuthService, session: Session, sink: Sink
) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("late", request=request)

    def page(status: int) -> Callable[[httpx.Request], httpx.Response]:
        return lambda _: httpx.Response(status, text="<html>")

    for answer, why in (
        (page(200), "did not answer with the project"),
        (page(502), "status 502"),
        (down, "cannot be reached"),
    ):
        transport = httpx.MockTransport(answer)
        app.dependency_overrides[get_repository_host_transport] = lambda t=transport: t
        resp = client.post(ROUTE, json=BODY)
        assert (resp.status_code, why in resp.text) == (422, True), resp.text
    assert nothing_stored(auth, session, sink)


def test_a_connection_that_cannot_be_saved_leaves_no_token(
    client: TestClient,
    auth: AuthService,
    session: Session,
    sink: Sink,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken() -> None:
        raise RuntimeError("the database went away")

    monkeypatch.setattr(session, "commit", broken)
    assert client.post(ROUTE, json=BODY).status_code == 500
    assert nothing_stored(auth, session, sink)


@pytest.mark.parametrize(
    "change",
    [
        {"path": "acme"},
        {"path": "acme/../x"},
        {"path": "group/sub/app"},
        {"base_url": "http://gitlab.example.com"},
        {"base_url": "https://user:pw@gitlab.example.com"},
        {"base_url": "https://gitlab.example.com?x=1"},
        {"base_url": "https://"},
        {"host": "gitlab.example.com"},
        {"token": ""},
        {"token": None},
        {"provider": "github"},
        {"provider": "bitbucket"},
    ],
    ids=str,
)
def test_a_body_that_does_not_fit_is_refused_before_any_request(
    client: TestClient,
    gitlab: GitLab,
    auth: AuthService,
    session: Session,
    sink: Sink,
    change: dict[str, Any],
) -> None:
    assert client.post(ROUTE, json={**BODY, **change}).status_code == 422
    assert gitlab.seen == [] and nothing_stored(auth, session, sink)


@pytest.mark.parametrize(
    "settings",
    [Settings(outbound_allowlist=["gitlab.internal"]), Settings(ssrf_allow_private=True)],
    ids=["allowlisted", "every private host"],
)
def test_a_private_server_is_connected_only_where_the_operator_allows_it(
    client: TestClient,
    gitlab: GitLab,
    addresses: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
) -> None:
    addresses["gitlab.internal"] = ["10.1.2.3"]
    body = {**BODY, "base_url": "https://gitlab.internal"}
    refused = client.post(ROUTE, json=body)
    assert refused.status_code == 422 and "not a public address" in refused.json()["detail"]
    assert gitlab.seen == []

    monkeypatch.setattr(repositories, "get_settings", lambda: settings)
    assert client.post(ROUTE, json=body).status_code == 201


def test_the_request_itself_is_refused_when_the_name_moved_to_a_private_address(
    app: FastAPI,
    client: TestClient,
    gitlab: GitLab,
    auth: AuthService,
    session: Session,
    sink: Sink,
    addresses: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a stand-in transport, so through the one production uses."""
    connected: list[str] = []

    def connect(_self: Any, request: httpx.Request) -> httpx.Response:
        connected.append(request.url.host)
        return gitlab(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", connect)
    app.dependency_overrides[get_repository_host_transport] = lambda: None

    addresses["gitlab.example.com"] = ["93.184.216.34", "10.0.0.5"]
    resp = client.post(ROUTE, json=BODY)
    assert resp.status_code == 422 and "not a public address" in resp.json()["detail"]
    assert connected == [] and nothing_stored(auth, session, sink)

    addresses["gitlab.example.com"] = ["93.184.216.34"]
    made = client.post(ROUTE, json=BODY)
    assert made.status_code == 201, made.text
    assert connected == ["93.184.216.34"], "the checked address, not the name again"

    addresses["gitlab.example.com"] = ["10.0.0.5"]
    resp = client.patch(f"{ROUTE}/{made.json()['id']}", json={"token": NEW_TOKEN})
    assert resp.status_code == 422 and len(connected) == 1
    assert stored(auth)[0]["token"] == TOKEN


def test_git_goes_to_the_checked_address_and_a_private_one_is_refused(
    addresses: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert board_transport.gitlab_git_address(BASE) == "93.184.216.34"
    addresses["gitlab.example.com"] = ["10.0.0.5"]
    with pytest.raises(board_transport.GitLabError, match="not a public address"):
        board_transport.gitlab_git_address(BASE)
    allowed = Settings(outbound_allowlist=["gitlab.example.com"])
    monkeypatch.setattr(board_transport, "get_settings", lambda: allowed)
    assert board_transport.gitlab_git_address(BASE) is None


def test_a_new_token_takes_the_place_of_the_old_one(
    client: TestClient, auth: AuthService, gitlab: GitLab
) -> None:
    one = f"{ROUTE}/{client.post(ROUTE, json=BODY).json()['id']}"

    gitlab.status = 401
    changes = {"token": NEW_TOKEN, "default_branch": "dev"}
    assert client.patch(one, json=changes).status_code == 422
    gitlab.status, gitlab.project_id = 200, 7
    resp = client.patch(one, json=changes)
    assert resp.status_code == 422 and "no longer the connected project" in resp.json()["detail"]
    assert stored(auth) == [{"base_url": BASE, "token": TOKEN}]
    assert client.get(one).json()["default_branch"] == "trunk"

    gitlab.project_id = 4242
    assert client.patch(one, json=changes).json()["default_branch"] == "dev"
    assert stored(auth) == [{"base_url": BASE, "token": NEW_TOKEN}]


def test_a_new_token_makes_up_for_a_deleted_secret(client: TestClient, auth: AuthService) -> None:
    one = f"{ROUTE}/{client.post(ROUTE, json=BODY).json()['id']}"
    auth.vault.delete_secret(WS, auth.vault.list_secrets(WS)[0].id)
    assert client.patch(one, json={"token": NEW_TOKEN}).status_code == 200
    assert stored(auth) == [{"base_url": BASE, "token": NEW_TOKEN}]


def test_a_github_connection_takes_no_token(
    client: TestClient, session: Session, auth: AuthService
) -> None:
    row = RepositoryConnection(workspace_id=WS, repo_id="1", name="acme/api")
    session.add(row)
    session.commit()
    assert client.patch(f"{ROUTE}/{row.id}", json={"token": TOKEN}).status_code == 422
    assert auth.vault.list_secrets(WS) == []


def test_only_an_admin_connects_a_project_or_replaces_its_token(
    app: FastAPI, client: TestClient, auth: AuthService
) -> None:
    one = f"{ROUTE}/{client.post(ROUTE, json=BODY).json()['id']}"
    for role in (UserRole.VIEWER, UserRole.MEMBER, UserRole.AGENT_RUNNER):
        act_as(app, role)
        assert client.post(ROUTE, json={**BODY, "path": "acme/two"}).status_code == 403
        assert client.patch(one, json={"token": NEW_TOKEN}).status_code == 403
    assert stored(auth) == [{"base_url": BASE, "token": TOKEN}]


def test_deactivating_keeps_the_token_so_activating_needs_no_new_one(
    client: TestClient, auth: AuthService
) -> None:
    """As disconnecting a board does; ``DELETE /auth/secrets/{id}`` removes it."""
    one = f"{ROUTE}/{client.post(ROUTE, json=BODY).json()['id']}"
    assert client.delete(one).json()["is_active"] is False
    assert stored(auth) == [{"base_url": BASE, "token": TOKEN}]
    assert client.patch(one, json={"is_active": True}).json()["is_active"] is True


def test_a_path_on_gitlab_and_another_server_is_refused_and_never_read_from_github(
    client: TestClient, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = client.post(ROUTE, json=BODY).json()
    refuse_other_github_server(session, WS, "acme/app")  # one connection: fine
    assert repositories.on_gitlab(session, WS, "acme/app")
    assert workspace_github_client(session, WS, "acme/app") is None
    client.delete(f"{ROUTE}/{made['id']}")
    assert repositories.on_gitlab(session, WS, "acme/app"), "a run may still be going"

    client.patch(f"{ROUTE}/{made['id']}", json={"is_active": True})
    session.add(
        RepositoryConnection(
            workspace_id=WS, provider=RepoProvider.GITHUB, repo_id="1", name="acme/app"
        )
    )
    session.commit()
    with pytest.raises(RepositoryOnTwoHosts, match=r"github\.com and gitlab\.example\.com"):
        refuse_other_github_server(session, WS, "acme/app")
    assert not repositories.on_gitlab(session, WS, "acme/app")


def test_githubs_own_sync_refuses_a_gitlab_connection(app: FastAPI, client: TestClient) -> None:
    app.dependency_overrides[get_github_client] = lambda: None  # never reached
    made = client.post(ROUTE, json=BODY).json()
    assert client.post(f"/integration/github/repos/{made['id']}/sync").status_code == 422
