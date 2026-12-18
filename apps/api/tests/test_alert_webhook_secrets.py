"""Alert webhooks are bound to the workspace whose own secret signed them (#321)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, StaticPool, create_engine, select
from sqlalchemy.orm import Session

from scf_api.auth.service import AuthService, get_auth_service
from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.settings import Settings, get_settings
from scf_contracts import UserRole
from scf_contracts.audit import AuditEvent
from scf_contracts.incident import AlertProvider
from scf_db.base import Base
from scf_db.models import Incident, Project, Workspace
from scf_integrations.alerts import get_alert_adapter

WS_A = uuid.UUID("00000000-0000-0000-0000-0000000321a1")
WS_B = uuid.UUID("00000000-0000-0000-0000-0000000321b2")
PROJECTS = {
    WS_A: uuid.UUID("00000000-0000-0000-0000-0000000321c3"),
    WS_B: uuid.UUID("00000000-0000-0000-0000-0000000321c4"),
}
SECRET_A = "workspace-a-datadog-secret"
SECRET_B = "workspace-b-datadog-secret"
PROCESS_SECRET = "process-wide-datadog-secret"
BODY = b'{"id":"e1","title":"High CPU","priority":"P1","aggreg_key":"svc:cpu"}'


class Sink:
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def emit(self, event: AuditEvent) -> None:
        self.events.append(event)


@pytest.fixture
def sink() -> Sink:
    return Sink()


@pytest.fixture
def service(sink: Sink) -> AuthService:
    return AuthService(secret_key=b"r" * 32, audit_sink=sink)


@pytest.fixture
def engine() -> Iterator[Engine]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for ws, project in PROJECTS.items():
            session.add(Workspace(id=ws, name="W", slug=f"w-{ws.hex[-4:]}"))
            session.flush()
            session.add(Project(id=project, workspace_id=ws, name="P", key="P"))
        session.commit()
    yield engine
    engine.dispose()


def _client(
    service: AuthService,
    engine: Engine,
    *,
    workspace_id: uuid.UUID = WS_A,
    role: UserRole = UserRole.ADMIN,
    # staging: outside development, without production's durable-store requirement (#420)
    environment: str = "staging",
) -> TestClient:
    app = create_app()
    settings = Settings(environment=environment, datadog_webhook_secret=PROCESS_SECRET)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_auth_service] = lambda: service
    app.dependency_overrides[get_db] = lambda: Session(engine)
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=uuid.uuid4(), workspace_id=workspace_id, role=role, auth_method="test"
    )
    return TestClient(app)


def _set(service: AuthService, engine: Engine, ws: uuid.UUID, secret: str) -> None:
    resp = _client(service, engine, workspace_id=ws).put(
        "/integrations/alerts/datadog/webhook-secret", json={"secret": secret}
    )
    assert resp.status_code == 204, resp.text


def _deliver(client: TestClient, secret: str, ws: uuid.UUID, delivery: str = "d1") -> int:
    adapter = get_alert_adapter(AlertProvider.DATADOG)
    headers = {
        adapter.signature_header: adapter.sign(secret, BODY),
        "X-Datadog-Delivery-Id": delivery,
    }
    resp = client.post(
        "/integrations/alerts/datadog/webhook",
        params={"workspace_id": str(ws), "project_id": str(PROJECTS[ws])},
        content=BODY,
        headers=headers,
    )
    return resp.status_code


def _incidents(engine: Engine, ws: uuid.UUID) -> int:
    with Session(engine) as session:
        return len(session.scalars(select(Incident).where(Incident.workspace_id == ws)).all())


# --- 1. set and clear, behind manage_keys, never returned -------------------- #


def test_admin_sets_replaces_and_clears_the_secret_without_it_coming_back(
    service: AuthService, engine: Engine, sink: Sink
) -> None:
    client = _client(service, engine)
    route = "/integrations/alerts/datadog/webhook-secret"
    first = client.put(route, json={"secret": SECRET_A})
    second = client.put(route, json={"secret": SECRET_B})
    assert (first.status_code, first.content) == (204, b"")
    assert (second.status_code, second.content) == (204, b"")
    stored = [s for s in service.vault.list_secrets(WS_A) if s.name == "alert-webhook-datadog"]
    assert [service.vault.get_secret(WS_A, s.id) for s in stored] == [SECRET_B]
    assert service.vault.list_secrets(WS_B) == []

    assert client.delete(route).status_code == 204
    assert service.vault.list_secrets(WS_A) == []
    actions = [e.action for e in sink.events]
    assert actions[-3:] == [
        "alert_webhook.secret_set",
        "alert_webhook.secret_set",
        "alert_webhook.secret_cleared",
    ]
    assert SECRET_A not in repr(sink.events) and SECRET_B not in repr(sink.events)


def test_a_malformed_body_is_refused_without_echoing_it(
    service: AuthService, engine: Engine
) -> None:
    client = _client(service, engine)
    route = "/integrations/alerts/datadog/webhook-secret"
    for body in ({"secret": "short-secret"}, {"secret": SECRET_A, "extra": SECRET_A}):
        resp = client.put(route, json=body)
        assert resp.status_code == 422
        assert "short-secret" not in resp.text and SECRET_A not in resp.text
    assert (
        client.put(
            "/integrations/alerts/nagios/webhook-secret", json={"secret": SECRET_A}
        ).status_code
        == 404
    )
    assert service.vault.list_secrets(WS_A) == []


@pytest.mark.parametrize("role", [UserRole.VIEWER, UserRole.AGENT_RUNNER, UserRole.MEMBER])
def test_only_a_key_manager_sets_or_clears_it(
    service: AuthService, engine: Engine, role: UserRole
) -> None:
    client = _client(service, engine, role=role)
    route = "/integrations/alerts/datadog/webhook-secret"
    assert client.put(route, json={"secret": SECRET_A}).status_code == 403
    assert client.delete(route).status_code == 403
    assert service.vault.list_secrets(WS_A) == []


# --- 2. verified with the named workspace's own secret ----------------------- #


def test_only_the_named_workspaces_own_secret_is_accepted(
    service: AuthService, engine: Engine
) -> None:
    _set(service, engine, WS_A, SECRET_A)
    _set(service, engine, WS_B, SECRET_B)
    client = _client(service, engine)

    assert _deliver(client, SECRET_B, WS_A, "other-workspace") == 401
    assert _deliver(client, PROCESS_SECRET, WS_A, "process-wide") == 401
    assert _incidents(engine, WS_A) == 0

    assert _deliver(client, SECRET_A, WS_A) == 202
    assert _incidents(engine, WS_A) == 1


def test_a_workspace_without_a_secret_refuses_every_delivery_outside_development(
    service: AuthService, engine: Engine
) -> None:
    _set(service, engine, WS_A, SECRET_A)
    client = _client(service, engine)
    assert _deliver(client, PROCESS_SECRET, WS_B) == 401
    assert _deliver(client, SECRET_A, WS_B) == 401
    assert _incidents(engine, WS_B) == 0


def test_alertmanager_carries_the_secret_as_a_bearer_token(
    service: AuthService, engine: Engine
) -> None:
    """#790: it cannot sign a body, and has no process-wide secret."""
    client = _client(service, engine, environment="development")
    route = "/integrations/alerts/alertmanager"
    alert = {"fingerprint": "f1", "labels": {"alertname": "ScrapeDown", "severity": "critical"}}

    def deliver(secret: str) -> int:
        return client.post(
            f"{route}/webhook",
            params={"workspace_id": str(WS_A), "project_id": str(PROJECTS[WS_A])},
            json={"status": "firing", "alerts": [alert]},
            headers={"Authorization": f"Bearer {secret}"},
        ).status_code

    assert deliver(SECRET_A) == 401
    assert client.put(f"{route}/webhook-secret", json={"secret": SECRET_A}).status_code == 204
    assert deliver(SECRET_B) == 401
    assert _incidents(engine, WS_A) == 0
    assert deliver(SECRET_A) == 202
    with Session(engine) as session:
        [incident] = session.scalars(select(Incident)).all()
    assert incident.workspace_id == WS_A
    assert incident.title == "ScrapeDown"


# --- 3. a delivery replayed to another workspace ----------------------------- #


def test_a_delivery_for_one_workspace_replayed_to_another_is_refused(
    service: AuthService, engine: Engine
) -> None:
    _set(service, engine, WS_A, SECRET_A)
    _set(service, engine, WS_B, SECRET_B)
    client = _client(service, engine)
    assert _deliver(client, SECRET_A, WS_A, "same-delivery") == 202
    assert _deliver(client, SECRET_A, WS_B, "same-delivery") == 401
    assert _incidents(engine, WS_B) == 0


# --- 4. the process-wide secret: a development fallback only ----------------- #


def test_the_process_wide_secret_is_a_fallback_only_in_development(
    service: AuthService, engine: Engine
) -> None:
    dev = _client(service, engine, environment="development")
    assert _deliver(dev, PROCESS_SECRET, WS_A) == 202
    # A workspace that stored its own secret no longer takes the fallback.
    _set(service, engine, WS_B, SECRET_B)
    assert _deliver(dev, PROCESS_SECRET, WS_B) == 401
    assert _deliver(dev, SECRET_B, WS_B) == 202

    for environment in ("staging", "preview"):
        client = _client(service, engine, environment=environment)
        assert _deliver(client, PROCESS_SECRET, WS_A, environment) == 401
