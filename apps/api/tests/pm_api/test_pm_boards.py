"""Every shipped tracker provider, several boards per project (#371)."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient

from scf_api.routers.pm import _SIGNATURE_HEADERS
from scf_api.services.pm_service import (
    PMConnectionAmbiguous,
    PMConnectionService,
    _default_transport_factory,
)
from scf_contracts.pm import PMProvider
from scf_db.models.enums import PMProvider as DbPMProvider
from scf_db.models.pm import PMConnection
from scf_integrations.pm.transport import HttpxJiraTransport, HttpxLinearTransport
from scf_integrations.pm.trello import mapping as trello_mapping

from .conftest import WORKSPACE_ID

CONNECTIONS = "/integrations/pm/connections"
GENERIC = {
    "base_url": "https://board.example.com/api",
    "endpoints": {
        "get": "/items/{external_id}",
        "create": "/items",
        "update": "/items/{external_id}",
        "list": "/items",
    },
    "fields": {"title": "name", "status": "state"},
    "status_map": {
        "backlog": "new",
        "unstarted": "todo",
        "started": "doing",
        "completed": "done",
        "canceled": "dropped",
    },
}


def _payload(project_id: uuid.UUID, provider: str, key: str = "ENG") -> dict:
    return {
        "provider": provider,
        "name": f"{provider} {key}",
        "project_id": str(project_id),
        "external_project_key": key,
        "auth_type": "api_token",
        "api_token": "tok",
        **({"api_key": "k3y"} if provider == "trello" else {}),
        **({"generic_config": GENERIC} if provider == "generic" else {}),
    }


@pytest.mark.parametrize("provider", list(PMProvider))
def test_every_contracts_provider_can_be_connected(
    client: TestClient, project_id: uuid.UUID, provider: PMProvider
) -> None:
    created = client.post(CONNECTIONS, json=_payload(project_id, provider.value))
    assert created.status_code == 201, created.text
    read = client.get(f"{CONNECTIONS}/{created.json()['id']}")
    assert read.json()["provider"] == provider.value


def test_new_connection_gets_its_own_providers_default_maps(
    client: TestClient, project_id: uuid.UUID
) -> None:
    body = client.post(CONNECTIONS, json=_payload(project_id, "trello")).json()
    assert body["status_map"] == trello_mapping.STATUS_OUT
    assert body["priority_map"] == trello_mapping.PRIORITY_OUT


def test_unknown_provider_is_422(client: TestClient, project_id: uuid.UUID) -> None:
    assert client.post(CONNECTIONS, json=_payload(project_id, "bugzilla")).status_code == 422


def test_several_boards_of_one_provider_per_project(
    client: TestClient, project_id: uuid.UUID
) -> None:
    first = client.post(CONNECTIONS, json=_payload(project_id, "github_issues", "acme/api"))
    second = client.post(CONNECTIONS, json=_payload(project_id, "github_issues", "acme/web"))
    assert (first.status_code, second.status_code) == (201, 201)
    again = client.post(CONNECTIONS, json=_payload(project_id, "github_issues", "acme/web"))
    assert again.status_code == 409


@pytest.mark.parametrize("provider", sorted(_SIGNATURE_HEADERS))
def test_one_webhook_route_serves_every_signing_provider(
    client: TestClient,
    project_id: uuid.UUID,
    pm_service: PMConnectionService,
    monkeypatch: pytest.MonkeyPatch,
    provider: PMProvider,
) -> None:
    received: list[str] = []

    def _receive(connection: PMConnection, body: bytes, headers: dict) -> tuple[int, None]:
        received.append(connection.provider.value)
        return 202, None

    monkeypatch.setattr(pm_service, "receive_webhook", _receive)
    conn = client.post(CONNECTIONS, json=_payload(project_id, provider.value)).json()
    resp = client.post(
        f"/integrations/pm/webhooks/{provider.value}/{conn['id']}",
        content=b"{}",
        headers={_SIGNATURE_HEADERS[provider][0]: "sig"},
    )
    # The documentation of these two asks for 200.
    answer = 200 if provider in (PMProvider.asana, PMProvider.linear) else 202
    assert resp.status_code == answer, resp.text
    assert received == [provider.value]


def test_webhook_path_provider_must_match_the_connection(
    client: TestClient, project_id: uuid.UUID
) -> None:
    conn = client.post(CONNECTIONS, json=_payload(project_id, "linear")).json()
    resp = client.post(
        f"/integrations/pm/webhooks/jira/{conn['id']}",
        content=b"{}",
        headers={"x-scf-pm-secret": "sig"},
    )
    assert resp.status_code == 404


def test_generic_has_no_webhook_intake(client: TestClient, project_id: uuid.UUID) -> None:
    conn = client.post(CONNECTIONS, json=_payload(project_id, "generic")).json()
    resp = client.post(
        f"/integrations/pm/webhooks/generic/{conn['id']}",
        content=b"{}",
        headers={"x-signature": "sig"},
    )
    assert resp.status_code == 404


@pytest.mark.parametrize("provider", list(DbPMProvider))
def test_transport_factory_never_hands_out_another_providers_transport(
    provider: DbPMProvider,
) -> None:
    transport = _default_transport_factory(
        PMConnection(provider=provider, external_base_url="https://tracker.example")
    )
    try:
        assert isinstance(transport, HttpxJiraTransport) == (provider is DbPMProvider.JIRA)
        assert isinstance(transport, HttpxLinearTransport) == (provider is DbPMProvider.LINEAR)
    finally:
        asyncio.run(transport.aclose())  # type: ignore[attr-defined]


def test_project_lookup_refuses_to_pick_between_boards(
    client: TestClient, project_id: uuid.UUID, pm_service: PMConnectionService
) -> None:
    client.post(CONNECTIONS, json=_payload(project_id, "linear", "ENG"))
    second = client.post(CONNECTIONS, json=_payload(project_id, "linear", "OPS")).json()
    with pytest.raises(PMConnectionAmbiguous, match="name the connection"):
        pm_service.get_adapter_for_project(WORKSPACE_ID, project_id, "linear")
    held = pm_service.get(WORKSPACE_ID, uuid.UUID(second["id"]))
    assert pm_service.adapter_for(held).ctx.external_project_key == "OPS"
