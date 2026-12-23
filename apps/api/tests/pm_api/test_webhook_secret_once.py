"""The webhook secret of a connection is shown once, to the admin who makes it (#1075)."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.service import AuthService, get_auth_service
from scf_api.auth.vault import SecretVault
from scf_api.observability.audit import AuditLog
from scf_api.services.workspace_export import iter_export
from scf_contracts import UserRole
from scf_contracts.audit import AuditEvent

from .conftest import OTHER_WORKSPACE_ID, WORKSPACE_ID

CONNECTIONS = "/integrations/pm/connections"


class Sink:
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def emit(self, event: AuditEvent) -> None:
        self.events.append(event)


@pytest.fixture
def sink() -> Sink:
    return Sink()


@pytest.fixture
def as_role(client_factory: Callable[..., TestClient], sink: Sink) -> Callable[..., TestClient]:
    auth = AuthService(secret_key=b"r" * 32, audit_sink=sink)

    def _as_role(role: UserRole = UserRole.ADMIN, workspace: uuid.UUID = WORKSPACE_ID):
        client = client_factory(role=role, workspace_id=workspace)
        assert isinstance(client.app, FastAPI)
        client.app.dependency_overrides[get_auth_service] = lambda: auth
        return client

    return _as_role


def _create(client: TestClient, project_id: uuid.UUID, **headers: str) -> dict:
    resp = client.post(
        CONNECTIONS,
        json={
            "provider": "github_issues",
            "name": "Issues",
            "project_id": str(project_id),
            "external_project_key": "acme/widgets",
            "auth_type": "api_token",
            "api_token": "tok",
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    assert resp.headers["cache-control"] == "no-store"
    return resp.json()


def _deliver(client: TestClient, connection_id: str, secret: str) -> int:
    body = json.dumps({"action": "opened", "delivery": uuid.uuid4().hex}).encode()
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post(
        f"/integrations/pm/webhooks/github_issues/{connection_id}",
        content=body,
        headers={
            "X-Hub-Signature-256": signature,
            "X-GitHub-Event": "issues",
            "X-GitHub-Delivery": uuid.uuid4().hex,
        },
    ).status_code


def test_each_secret_is_shown_once_and_the_old_one_stops_working(
    as_role: Callable[..., TestClient], project_id: uuid.UUID, vault: SecretVault
) -> None:
    admin = as_role()
    created = _create(admin, project_id)
    old, url = created["webhook_secret"], f"{CONNECTIONS}/{created['id']}"
    assert _deliver(admin, created["id"], old) == 202

    replaced = admin.post(f"{url}/webhook-secret")
    assert replaced.status_code == 200, replaced.text
    assert replaced.headers["cache-control"] == "no-store"
    new = replaced.json()["webhook_secret"]
    assert new != old

    assert _deliver(admin, created["id"], old) == 401
    assert _deliver(admin, created["id"], new) == 202
    assert len(vault.list_secrets(WORKSPACE_ID)) == 2  # the credential and the new secret
    later = [
        admin.get(CONNECTIONS),
        admin.get(url),
        admin.patch(url, json={"name": "Renamed"}),
        admin.delete(url),
    ]
    for answer in later:
        assert answer.status_code == 200
        assert old not in answer.text
        assert new not in answer.text
        assert '"webhook_secret"' not in answer.text


def test_a_retried_request_does_not_replay_the_secret(
    as_role: Callable[..., TestClient], project_id: uuid.UUID
) -> None:
    admin = as_role()
    url = f"{CONNECTIONS}/{_create(admin, project_id)['id']}/webhook-secret"
    first, second = (admin.post(url, headers={"Idempotency-Key": "k1"}) for _ in range(2))
    assert first.json()["webhook_secret"] != second.json()["webhook_secret"]


def test_only_an_admin_of_the_workspace_makes_a_new_one(
    as_role: Callable[..., TestClient], project_id: uuid.UUID
) -> None:
    created = _create(as_role(), project_id)
    url = f"{CONNECTIONS}/{created['id']}/webhook-secret"
    for role in (UserRole.MEMBER, UserRole.VIEWER, UserRole.AGENT_RUNNER):
        assert as_role(role).post(url).status_code == 403
    assert as_role(workspace=OTHER_WORKSPACE_ID).post(url).status_code == 404
    assert _deliver(as_role(), created["id"], created["webhook_secret"]) == 202


def test_a_connection_whose_secret_was_deleted_gets_a_new_one(
    as_role: Callable[..., TestClient], project_id: uuid.UUID, vault: SecretVault
) -> None:
    admin = as_role()
    created = _create(admin, project_id)
    for info in vault.list_secrets(WORKSPACE_ID):
        vault.delete_secret(WORKSPACE_ID, info.id)
    assert _deliver(admin, created["id"], created["webhook_secret"]) == 401
    new = admin.post(f"{CONNECTIONS}/{created['id']}/webhook-secret").json()["webhook_secret"]
    assert _deliver(admin, created["id"], new) == 202


def test_it_is_in_no_audit_record_log_or_export(
    as_role: Callable[..., TestClient],
    project_id: uuid.UUID,
    sink: Sink,
    audit: AuditLog,
    session_factory: sessionmaker[Session],
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    caplog.set_level(logging.DEBUG)
    admin = as_role()
    created = _create(admin, project_id)
    new = admin.post(f"{CONNECTIONS}/{created['id']}/webhook-secret").json()["webhook_secret"]

    made = [e for e in sink.events if e.action == "pm_webhook.secret_set"]
    assert [str(e.target_id) for e in made] == [created["id"]] * 2
    with session_factory() as session:
        exported = "".join(iter_export(session.get_bind(), WORKSPACE_ID, tmp_path))
    assert created["id"] in exported
    kept = [str(sink.events), str(audit.store.all()), caplog.text, exported]
    for secret in (created["webhook_secret"], new):
        assert not [text for text in kept if secret in text]
