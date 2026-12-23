"""A live MCP connection sends its own workspace's token, and only to an allowed address."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scf_api.auth.crypto import default_cipher
from scf_api.auth.service import AuthService
from scf_api.auth.vault import SecretVault
from scf_api.main import create_app
from scf_api.routers import mcp as mcp_router
from scf_api.services import mcp_transport
from scf_api.settings import Settings
from scf_contracts import MCPAuth, MCPAuthType, MCPConnection, ScfError
from scf_contracts.enums import APIKeyKind
from scf_mcp import MCPConnectionManager
from scf_mcp.exceptions import MCPSecurityError, MCPTransportUnavailableError

PUBLIC = "http://93.184.216.34/mcp"  # an address, so no test needs DNS
PRIVATE = "http://10.0.0.5/mcp"
REF = "secret://mcp/docs"
ALICE, BOB = uuid.uuid4(), uuid.uuid4()


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch) -> SecretVault:
    """A vault in which only Alice's workspace has a token; the environment has one too."""
    vault = SecretVault(cipher=default_cipher(b"k" * 32))
    vault.put_secret(
        workspace_id=ALICE, name="mcp/docs", secret="alice-token", kind=APIKeyKind.MCP_TOKEN
    )
    monkeypatch.setattr(mcp_transport, "get_auth_service", lambda: AuthService(vault=vault))
    monkeypatch.setenv("MCP_TOKEN", "environment-token")
    return vault


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    settings = Settings(environment="development")
    monkeypatch.setattr(mcp_transport, "get_settings", lambda: settings)
    return settings


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Every request that reached the network, each answered with an empty JSON-RPC result."""
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.url.path == "/moved":
            return httpx.Response(307, headers={"Location": PRIVATE})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": len(sent), "result": {}})

    monkeypatch.setattr(httpx, "HTTPTransport", lambda: httpx.MockTransport(answer))
    return sent


def _connection(endpoint: str = PUBLIC, ref: str | None = None, *, authed: bool = True):
    auth = MCPAuth(type=MCPAuthType.OAUTH, token_ref=ref) if authed else MCPAuth()
    return MCPConnection(id="docs", name="docs", endpoint=endpoint, auth=auth)


def _token_sent(sent: list[httpx.Request], conn: MCPConnection, workspace: uuid.UUID | None):
    transport = mcp_transport.connection_transport_factory()(conn, workspace)
    transport._ensure_session()
    return sent[0].headers.get("Authorization")


def test_a_connection_sends_its_own_workspaces_token(vault, settings, sent) -> None:
    assert _token_sent(sent, _connection(ref=REF), ALICE) == "Bearer alice-token"


@pytest.mark.parametrize("workspace", [BOB, None])
def test_no_one_else_gets_that_token_or_the_environments(
    vault, settings, sent, workspace: uuid.UUID | None
) -> None:
    with pytest.raises(MCPSecurityError):
        _token_sent(sent, _connection(ref=REF), workspace)
    assert sent == []


def test_only_an_mcp_token_can_be_referenced(vault, settings, sent) -> None:
    vault.put_secret(
        workspace_id=ALICE, name="openai", secret="model-key", kind=APIKeyKind.MODEL_PROVIDER
    )
    with pytest.raises(MCPSecurityError):
        _token_sent(sent, _connection(ref="secret://openai"), ALICE)


def test_the_environments_token_is_for_development_only(vault, settings, sent) -> None:
    assert _token_sent(sent, _connection(), ALICE) == "Bearer environment-token"
    sent.clear()
    settings.environment = "production"
    with pytest.raises(MCPSecurityError, match="token_ref"):
        _token_sent(sent, _connection(), ALICE)
    assert _token_sent(sent, _connection(authed=False), ALICE) is None


def test_a_private_address_is_refused_unless_the_operator_allows_it(settings, sent) -> None:
    transport = mcp_transport.connection_transport_factory()(_connection(PRIVATE, authed=False))
    with pytest.raises(MCPTransportUnavailableError):
        transport.list_resources()
    assert sent == []

    settings.outbound_allowlist = ["10.0.0.5"]
    transport = mcp_transport.connection_transport_factory()(_connection(PRIVATE, authed=False))
    transport._ensure_session()
    assert sent[0].url == PRIVATE


@pytest.mark.parametrize("follow", [False, True])
def test_a_redirect_to_a_private_address_is_refused(settings, sent, follow: bool) -> None:
    moved = "http://93.184.216.34/moved"
    transport = mcp_transport.connection_transport_factory()(_connection(moved, authed=False))
    transport._client.follow_redirects = follow  # off by default; the guard holds either way
    with pytest.raises(ScfError):
        transport.list_resources()
    assert {str(request.url) for request in sent} == {moved}


@pytest.fixture
def client(
    mcp_database: None,
    vault,
    settings,
    sent,
    monkeypatch: pytest.MonkeyPatch,
    authenticate_app: Callable[..., FastAPI],
) -> Iterator[TestClient]:
    """The API with the manager it builds itself when live transport is on."""
    monkeypatch.setenv("MCP_LIVE_TRANSPORT", "true")
    manager: MCPConnectionManager = mcp_router._mcp_manager_singleton.__wrapped__()
    app = create_app()
    authenticate_app(app)
    app.dependency_overrides[mcp_router.get_mcp_manager] = lambda: manager
    with TestClient(app) as client:
        yield client


def test_the_api_refuses_a_missing_token_and_a_private_address(client: TestClient, sent) -> None:
    def register(conn: MCPConnection) -> httpx.Response:
        return client.post("/mcp/connections", json=conn.model_dump(mode="json"))

    assert register(_connection(ref=REF)).status_code == 422  # not this workspace's token
    assert register(_connection(PRIVATE, authed=False)).status_code == 201
    assert client.get("/mcp/connections/docs/resources").status_code == 503
    assert sent == []
