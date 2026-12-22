"""The live transport of a registered MCP connection, for the API, the gateway and the worker."""

from __future__ import annotations

import os
import uuid

from scf_api.auth.service import get_auth_service
from scf_api.auth.vault import SecretNotFoundError
from scf_api.security.ssrf import SsrfPinnedTransport
from scf_api.settings import get_settings
from scf_contracts import MCPConnection
from scf_contracts.enums import APIKeyKind
from scf_mcp import TransportFactory, live_transport_factory
from scf_mcp.exceptions import MCPSecurityError

#: ``auth.token_ref`` is this, then the name of the workspace's ``mcp_token`` secret.
TOKEN_REF_PREFIX = "secret://"


def connection_token(conn: MCPConnection, workspace_id: uuid.UUID | None) -> str | None:
    """The token ``conn.auth.token_ref`` names in the vault of ``workspace_id``.

    Only a connection without a reference, in development, gets ``MCP_TOKEN``.
    """
    ref = conn.auth.token_ref
    if ref is None:
        if get_settings().environment == "development":
            return os.environ.get("MCP_TOKEN")
        raise MCPSecurityError(f"connection {conn.id!r} needs auth.token_ref (secret://mcp/<slug>)")
    if workspace_id is None:
        raise MCPSecurityError(
            f"connection {conn.id!r} belongs to no workspace, so its token cannot be looked up; "
            "register it through the API"
        )
    vault = get_auth_service().vault
    try:
        # Only an MCP token: the workspace's other secrets are not for MCP servers.
        stored = next(
            s
            for s in vault.list_secrets(workspace_id)
            if s.kind is APIKeyKind.MCP_TOKEN and TOKEN_REF_PREFIX + s.name == ref
        )
        return vault.get_secret(workspace_id, stored.id)
    except (StopIteration, SecretNotFoundError):  # or expired
        raise MCPSecurityError(
            f"the workspace's vault holds no usable mcp_token secret for {ref!r}"
        ) from None


def connection_transport_factory() -> TransportFactory:
    """Transports that use the connection's own token and only reach allowed addresses."""
    settings = get_settings()
    return live_transport_factory(
        token_resolver=connection_token,
        http_transport=lambda: SsrfPinnedTransport(
            allow_private=settings.ssrf_allow_private, allowlist=settings.outbound_allowlist
        ),
        timeout_s=float(os.environ.get("MCP_HTTP_TIMEOUT_S", "30")),
        protocol_version=os.environ.get("MCP_PROTOCOL_VERSION", "2025-06-18"),
    )
