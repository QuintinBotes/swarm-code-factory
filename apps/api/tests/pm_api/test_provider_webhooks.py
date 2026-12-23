"""Webhooks set up the way each provider's own documentation says (#1083).

The stand-ins below send what the pages named in ``docs/integrations/byok-and-boards.md``
describe; no test talks to a real provider.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.vault import SecretVault
from scf_api.observability.audit import AuditLog
from scf_api.services import pm_service as pm_service_module
from scf_api.services.pm_service import PMConnectionService
from scf_api.settings import get_settings
from scf_contracts import UserRole
from scf_contracts.pm import PMConnectionConfig
from scf_db.models import Project, Workspace
from scf_db.models.pm import PMWebhookDelivery

from .conftest import OTHER_WORKSPACE_ID, WORKSPACE_ID
from .test_pm_boards import CONNECTIONS, GENERIC, _payload

#: The providers' own secrets.
THEIRS = "made-by-the-provider"


@pytest.fixture(autouse=True)
def public_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "public_url", "https://scf.example.com/api")


@pytest.fixture
def connect(client: TestClient, project_id: uuid.UUID) -> Callable[[str], dict]:
    def _connect(provider: str) -> dict:
        created = client.post(CONNECTIONS, json=_payload(project_id, provider))
        assert created.status_code == 201, created.text
        return created.json()

    return _connect


def _path(conn: dict) -> str:
    return f"/integrations/pm/webhooks/{conn['provider']}/{conn['id']}"


def _set_up(client: TestClient, conn: dict) -> dict:
    answer = client.post(f"{CONNECTIONS}/{conn['id']}/webhook-setup")
    assert answer.status_code == 200, answer.text
    return answer.json()


def _enter(client: TestClient, conn: dict, secret: str = THEIRS):
    return client.put(f"{CONNECTIONS}/{conn['id']}/webhook-secret", json={"secret": secret})


def _hello(client: TestClient, conn: dict, secret: str = THEIRS):
    """What Asana sends first to a new webhook's address."""
    return client.post(_path(conn), content=b"{}", headers={"X-Hook-Secret": secret})


def _hmac(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _asana_event(client: TestClient, conn: dict, secret: str, events: list | None = None):
    task = {"action": "changed", "resource": {"gid": "77", "resource_type": "task"}}
    story = {"action": "added", "resource": {"gid": "5", "resource_type": "story"}}
    body = json.dumps({"events": [story, task] if events is None else events}).encode()
    return client.post(_path(conn), content=body, headers={"X-Hook-Signature": _hmac(secret, body)})


# --- Asana --------------------------------------------------------------------- #


def test_asana_makes_the_secret_while_an_admin_sets_the_webhook_up(
    client: TestClient, connect, session_factory: sessionmaker[Session], vault: SecretVault
) -> None:
    conn = connect("asana")
    waiting = _set_up(client, conn)
    assert waiting["webhook_setup_until"] and not waiting["has_webhook_secret"]
    answer = _hello(client, conn)
    assert (answer.status_code, answer.headers["x-hook-secret"]) == (200, THEIRS)

    shown = client.get(f"{CONNECTIONS}/{conn['id']}")
    assert shown.json()["has_webhook_secret"] and not shown.json()["webhook_setup_until"]
    assert THEIRS not in shown.text
    assert _asana_event(client, conn, THEIRS, []).status_code == 200  # the heartbeat
    assert _asana_event(client, conn, THEIRS).status_code == 200
    assert _asana_event(client, conn, conn["webhook_secret"]).status_code == 401
    with session_factory() as session:
        assert {d.external_id for d in session.query(PMWebhookDelivery)} == {None, "77"}
    assert len(vault.list_secrets(WORKSPACE_ID)) == 2  # the credential and Asana's secret


def test_a_stranger_who_knows_the_address_sets_no_secret(client: TestClient, connect) -> None:
    conn = connect("asana")
    assert _hello(client, conn, "stranger").status_code == 401  # nobody asked for a set-up
    assert _asana_event(client, conn, "stranger").status_code == 401
    _set_up(client, conn)
    assert _hello(client, conn).status_code == 200
    second = _hello(client, conn, "stranger")
    assert second.status_code == 401 and "x-hook-secret" not in second.headers
    assert _asana_event(client, conn, "stranger").status_code == 401
    assert _asana_event(client, conn, THEIRS).status_code == 200


def test_a_set_up_request_replaces_no_secret_that_is_there(
    client: TestClient, connect, pm_service
) -> None:
    """Also while a set-up waits: the admin made a secret after asking for it."""
    conn = connect("asana")
    _set_up(client, conn)
    made = client.post(f"{CONNECTIONS}/{conn['id']}/webhook-secret").json()["webhook_secret"]
    assert _hello(client, conn, "stranger").status_code == 401
    assert _asana_event(client, conn, made).status_code == 200


def test_a_set_up_ends_after_a_while(
    client: TestClient, connect, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect("asana")
    _set_up(client, conn)
    later = datetime.now(UTC) + timedelta(minutes=pm_service_module.WEBHOOK_SETUP_MINUTES)
    monkeypatch.setattr(pm_service_module, "_now", lambda: later)
    assert _hello(client, conn).status_code == 401


@pytest.mark.parametrize("secret", ["", " ", "a" * 513])
def test_asana_gives_no_empty_or_endless_secret(client: TestClient, connect, secret: str) -> None:
    conn = connect("asana")
    _set_up(client, conn)
    assert _hello(client, conn, secret).status_code == 401
    assert _asana_event(client, conn, secret or "x").status_code == 401


def test_two_set_up_requests_at_once_leave_one_secret(
    pg_database: Engine, vault: SecretVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = sessionmaker(pg_database, expire_on_commit=False)
    service = PMConnectionService(session_factory=factory, vault=vault, audit=AuditLog())
    with factory() as session:
        session.add(Workspace(id=WORKSPACE_ID, name="W", slug="w"))
        session.flush()
        project = Project(workspace_id=WORKSPACE_ID, name="P", key="P")
        session.add(project)
        session.commit()
        config = PMConnectionConfig(**_payload(project.id, "asana"))
    conn = service.create(WORKSPACE_ID, config)
    service.start_webhook_setup(WORKSPACE_ID, conn.id)
    put = service._put_webhook_secret

    def slowly(*args: Any) -> tuple[str, str]:
        time.sleep(0.3)  # both are inside, unless one waits for the other
        return put(*args)

    monkeypatch.setattr(service, "_put_webhook_secret", slowly)
    with ThreadPoolExecutor(2) as pool:
        answers = pool.map(lambda s: service.accept_handshake(conn.id, secret=s), ["a", "b"])
        assert sorted(answers) == [False, True]


# --- monday.com ---------------------------------------------------------------- #


def _challenge(client: TestClient, conn: dict, token: object = "t0k3n"):
    return client.post(_path(conn), json={"challenge": token})


def _monday_event(client: TestClient, conn: dict, secret: str = THEIRS, **claims: object):
    token = jwt.encode(
        {"aud": conn["webhook_url"], "exp": time.time() + 60, "accountId": 1, **claims},
        secret,
        algorithm="HS256",
    )
    body = {"event": {"type": "create_item", "pulseId": 9, "at": uuid.uuid4().hex}}
    return client.post(_path(conn), json=body, headers={"Authorization": token})


def test_monday_proves_the_address_once_and_signs_with_the_apps_secret(
    client: TestClient, connect
) -> None:
    conn = connect("monday")
    assert _challenge(client, conn).status_code == 401  # nobody asked for a set-up
    assert _enter(client, conn).status_code == 200
    _set_up(client, conn)
    answer = _challenge(client, conn)
    assert (answer.status_code, answer.json()) == (200, {"challenge": "t0k3n"})
    assert answer.headers["content-type"] == "application/json"
    assert _challenge(client, conn).status_code == 401
    assert _monday_event(client, conn).status_code == 202


def test_only_a_short_text_is_sent_back_to_monday(client: TestClient, connect) -> None:
    conn = connect("monday")
    _set_up(client, conn)
    for token in ("a" * 1024, {"a": 1}, ""):
        assert _challenge(client, conn, token).status_code == 401
    assert _challenge(client, conn).status_code == 200


def test_monday_refuses_a_forged_a_stale_and_another_address_token(
    client: TestClient, connect
) -> None:
    conn = connect("monday")
    assert _enter(client, conn).status_code == 200
    assert _monday_event(client, conn, "stranger").status_code == 401
    assert _monday_event(client, conn, exp=time.time() - 1).status_code == 401
    assert _monday_event(client, conn, aud="https://other.example.com").status_code == 401
    unsigned = jwt.encode({"aud": conn["webhook_url"], "exp": time.time() + 60}, "", "none")
    sent = client.post(_path(conn), json={"event": {}}, headers={"Authorization": unsigned})
    assert sent.status_code == 401


# --- secrets that the provider makes ------------------------------------------- #


def _signed(conn: dict, body: bytes, secret: str) -> dict[str, str]:
    if conn["provider"] == "clickup":
        return {"X-Signature": _hmac(secret, body)}
    if conn["provider"] == "linear":
        return {"Linear-Signature": _hmac(secret, body)}
    signed = body + conn["webhook_url"].encode()
    digest = hmac.new(secret.encode(), signed, hashlib.sha1).digest()
    return {"X-Trello-Webhook": base64.b64encode(digest).decode()}


def _event(client: TestClient, conn: dict, secret: str) -> int:
    body = json.dumps({"nonce": uuid.uuid4().hex, "webhookTimestamp": time.time_ns() // 10**6})
    raw = body.encode()
    return client.post(_path(conn), content=raw, headers=_signed(conn, raw, secret)).status_code


@pytest.mark.parametrize("provider", ["clickup", "linear", "trello"])
def test_an_admin_enters_the_secret_that_the_provider_made(
    client: TestClient, connect, vault: SecretVault, audit: AuditLog, provider: str
) -> None:
    conn = connect(provider)
    accepted = 200 if provider == "linear" else 202
    assert _event(client, conn, conn["webhook_secret"]) == accepted
    entered = _enter(client, conn, f" {THEIRS}\n")
    assert entered.status_code == 200, entered.text
    assert THEIRS not in entered.text
    assert _event(client, conn, THEIRS) == accepted
    assert _event(client, conn, conn["webhook_secret"]) == 401  # SCF's is gone
    assert _event(client, conn, "stranger") == 401
    assert len(vault.list_secrets(WORKSPACE_ID)) == 2
    assert THEIRS not in client.get(f"{CONNECTIONS}/{conn['id']}").text
    assert THEIRS not in str(audit.store.all())


@pytest.mark.parametrize("secret", ["", "  ", "\n"])
def test_an_empty_secret_is_refused_and_changes_nothing(
    client: TestClient, connect, secret: str
) -> None:
    conn = connect("clickup")
    assert _enter(client, conn).status_code == 200
    assert _enter(client, conn, secret).status_code == 422
    assert _event(client, conn, THEIRS) == 202
    assert _event(client, conn, secret) == 401


def test_who_may_enter_a_secret_and_for_what(
    client: TestClient, client_factory: Callable[..., TestClient], connect
) -> None:
    conn = connect("clickup")
    setup = f"{CONNECTIONS}/{conn['id']}/webhook-setup"
    member = client_factory(role=UserRole.MEMBER)
    assert (_enter(member, conn).status_code, member.post(setup).status_code) == (403, 403)
    stranger = client_factory(workspace_id=OTHER_WORKSPACE_ID)
    assert (_enter(stranger, conn).status_code, stranger.post(setup).status_code) == (404, 404)
    assert client.post(setup).status_code == 422  # ClickUp has no handshake
    assert _enter(client, connect("github_issues")).status_code == 422  # SCF makes this one


def test_trellos_address_is_the_configured_one_and_stays_what_it_was(
    client: TestClient, connect, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect("trello")
    assert conn["webhook_url"] == f"https://scf.example.com/api{_path(conn)}"
    assert client.head(_path(conn)).status_code == 200  # Trello asks before it makes a webhook
    assert _enter(client, conn).status_code == 200
    raw = b'{"action": {}}'
    for_other = _signed({**conn, "webhook_url": f"http://testserver{_path(conn)}"}, raw, THEIRS)
    assert client.post(_path(conn), content=raw, headers=for_other).status_code == 401
    monkeypatch.setattr(get_settings(), "public_url", "https://new.example.com")
    assert _event(client, conn, THEIRS) == 202  # the webhook at Trello still has the old one
    moved = _enter(client, conn).json()
    assert moved["webhook_url"] == f"https://new.example.com{_path(conn)}"
    assert _event(client, moved, THEIRS) == 202


# --- connecting ---------------------------------------------------------------- #


def test_trello_needs_its_key_and_generic_its_mapping(
    client: TestClient, project_id: uuid.UUID
) -> None:
    for provider, missing in (("trello", "api_key"), ("generic", "generic_config")):
        payload = _payload(project_id, provider)
        del payload[missing]
        refused = client.post(CONNECTIONS, json=payload)
        assert refused.status_code == 422 and missing in refused.json()["detail"]
    other = {**_payload(project_id, "clickup"), "generic_config": GENERIC}
    assert client.post(CONNECTIONS, json=other).status_code == 422


@pytest.mark.parametrize(
    "wrong",
    [
        {"base_url": "https://10.0.0.7/api"},
        {"base_url": "http://board.example.com"},
        {"endpoints": {**GENERIC["endpoints"], "get": "@other.example.com/{external_id}"}},
        {"fields": {"title": "name"}},
        {"auth_header_name": "X: y"},
    ],
)
def test_a_generic_mapping_is_checked_when_made_and_when_changed(
    client: TestClient, connect, project_id: uuid.UUID, wrong: dict
) -> None:
    bad = {**GENERIC, **wrong}
    refused = client.post(
        CONNECTIONS, json={**_payload(project_id, "generic", "B"), "generic_config": bad}
    )
    assert refused.status_code == 422, refused.text
    url = f"{CONNECTIONS}/{connect('generic')['id']}"
    assert client.patch(url, json={"generic_config": bad}).status_code == 422
    assert client.patch(url, json={"generic_config": GENERIC}).status_code == 200


def test_the_stored_generic_mapping_reaches_the_board(
    connect, pm_service, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = pm_service.get(WORKSPACE_ID, uuid.UUID(connect("generic")["id"]))
    adapter = pm_service.adapter_for(conn)
    assert adapter.config.base_url == GENERIC["base_url"]
    assert adapter._headers["Authorization"] == "tok"
