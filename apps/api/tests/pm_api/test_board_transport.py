"""A board is saved and asked only at an address the deployment allows."""

from __future__ import annotations

import asyncio
import socket
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.vault import SecretVault
from scf_api.observability.audit import AuditLog
from scf_api.services import board_transport, pm_service
from scf_api.services.pm_service import PMConnectionService
from scf_api.settings import Settings
from scf_db.models.enums import PMConnectionStatus
from scf_db.models.pm import PMConnection
from scf_integrations.pm.errors import ProviderError

from .conftest import WORKSPACE_ID

CONNECTIONS = "/integrations/pm/connections"
KEY = "board-key"
PATHS = {"gitlab": "/api/v4", "jira": "", "github_issues": "/api/v3"}


@pytest.fixture
def allow(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Gives the API these settings; until it is called nothing private is allowed."""

    def _allow(**values: Any) -> None:
        settings = Settings(**values)
        monkeypatch.setattr(pm_service, "get_settings", lambda: settings)
        monkeypatch.setattr(board_transport, "get_settings", lambda: settings)

    _allow()
    return _allow


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Every request that reached the network; a host named ``moved`` redirects."""
    sent: list[httpx.Request] = []

    async def answer(_self: Any, request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.headers["host"].startswith("moved"):
            return httpx.Response(302, headers={"Location": "https://elsewhere.example/x"})
        return httpx.Response(200, json={"username": "bot", "full_name": "acme/widgets"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)
    return sent


@pytest.fixture
def boards(
    session_factory: sessionmaker[Session], vault: SecretVault, audit: AuditLog
) -> PMConnectionService:
    """The service as the API and the worker build it, with its own transports."""
    return PMConnectionService(session_factory=session_factory, vault=vault, audit=audit)


@pytest.fixture
def stored(
    session_factory: sessionmaker[Session], vault: SecretVault, project_id: uuid.UUID
) -> Callable[..., uuid.UUID]:
    """A connection that an earlier version saved."""

    def _stored(provider: str, address: str) -> uuid.UUID:
        key = vault.put_secret(
            workspace_id=WORKSPACE_ID, name="k", secret=KEY, kind="integration_token"
        )
        with session_factory() as session:
            row = PMConnection(
                workspace_id=WORKSPACE_ID,
                provider=provider,
                name="Board",
                project_id=project_id,
                external_base_url=address + PATHS[provider],
                external_project_key="acme/widgets",
                external_project_id="acme/widgets",
                auth_type="api_token",
                credential_ref=str(key.id),
                config={"api_token_email": "bot@example.com"},
                status=PMConnectionStatus.CONNECTED,
            )
            session.add(row)
            session.commit()
            return row.id

    return _stored


def _save(client: TestClient, project_id: uuid.UUID, address: str) -> httpx.Response:
    return client.post(
        CONNECTIONS,
        json={
            "provider": "gitlab",
            "name": "Board",
            "project_id": str(project_id),
            "external_base_url": address,
            "external_project_key": "acme/widgets",
            "auth_type": "api_token",
            "api_token": KEY,
        },
    )


@pytest.mark.parametrize(
    ("address", "said"),
    [
        ("https://git.internal/api/v4", "SCF_OUTBOUND_ALLOWLIST"),
        ("https://10.0.0.7/api/v4", "SCF_OUTBOUND_ALLOWLIST"),
        ("https://127.0.0.1/api/v4", "not a public address"),
        ("https://169.254.169.254/", "not a public address"),
        ("http://git.example.com/api/v4", "unencrypted"),
        ("ftp://git.example.com", "https://"),
        ("https://bot@git.example.com/api/v4", "in their own fields"),
    ],
)
def test_an_address_that_is_refused_is_not_saved(
    client: TestClient, project_id: uuid.UUID, vault: SecretVault, allow, address: str, said: str
) -> None:
    refused = _save(client, project_id, address)
    assert refused.status_code == 422, refused.text
    assert said in refused.json()["detail"]
    assert client.get(CONNECTIONS).json() == []
    assert vault.list_secrets(WORKSPACE_ID) == []


def test_a_name_that_is_not_found_is_not_saved(
    client: TestClient, project_id: uuid.UUID, allow, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unknown(*_a: Any, **_k: Any) -> Any:
        raise socket.gaierror("unknown")

    monkeypatch.setattr("scf_api.security.ssrf.socket.getaddrinfo", unknown)
    refused = _save(client, project_id, "https://git.example.com/api/v4")
    assert "git.example.com could not be found" in refused.json()["detail"]


@pytest.mark.parametrize(
    "settings", [{"outbound_allowlist": ["git.internal"]}, {"ssrf_allow_private": True}]
)
def test_the_operator_can_allow_a_private_address(
    client: TestClient, project_id: uuid.UUID, allow, sent, boards, settings: dict[str, Any]
) -> None:
    allow(**settings)
    # A stand-in on the operator's own network may be http, as in a development stack.
    saved = _save(client, project_id, "http://git.internal:8080/api/v4")
    assert saved.status_code == 201, saved.text
    health = asyncio.run(boards.test_connection(WORKSPACE_ID, uuid.UUID(saved.json()["id"])))
    assert (health.status, health.error) == ("connected", None)
    [request] = sent
    assert request.headers["host"] == "git.internal:8080"
    assert request.headers["authorization"] == f"Bearer {KEY}"


@pytest.mark.parametrize("provider", PATHS)
def test_a_saved_connection_at_a_private_address_says_what_to_do(
    allow, sent, boards, stored, provider: str
) -> None:
    connection = stored(provider, "https://board.internal")
    health = asyncio.run(boards.test_connection(WORKSPACE_ID, connection))
    assert health.status == "error"
    assert "board.internal is not a public address" in (health.error or "")
    assert "SCF_OUTBOUND_ALLOWLIST" in (health.error or "")
    assert sent == []


@pytest.mark.parametrize("provider", PATHS)
def test_a_request_goes_to_the_address_that_was_checked(
    allow, sent, boards, stored, provider: str
) -> None:
    connection = stored(provider, "https://board.example")
    asyncio.run(boards.test_connection(WORKSPACE_ID, connection))
    [request] = sent
    assert request.url.host == "93.184.216.34"
    assert request.headers["host"] == "board.example"
    assert request.extensions["sni_hostname"] == "board.example"


@pytest.mark.parametrize("provider", PATHS)
def test_a_redirect_is_reported(allow, sent, boards, stored, provider: str) -> None:
    connection = stored(provider, "https://moved.example")
    adapter = boards.adapter_for(boards.get(WORKSPACE_ID, connection))
    with pytest.raises(ProviderError, match=r"moved\.example redirects to another address"):
        asyncio.run(adapter.fetch_external("1"))
    assert [request.headers["host"] for request in sent] == ["moved.example"]


def test_a_name_that_is_not_found_now_is_worth_another_try(
    allow, boards, stored, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unknown(*_a: Any, **_k: Any) -> Any:
        raise socket.gaierror("unknown")

    monkeypatch.setattr("scf_api.security.ssrf.socket.getaddrinfo", unknown)
    adapter = boards.adapter_for(
        boards.get(WORKSPACE_ID, stored("gitlab", "https://board.example"))
    )
    with pytest.raises(httpx.ConnectError, match=r"board\.example could not be found"):
        asyncio.run(adapter.fetch_external("1"))
