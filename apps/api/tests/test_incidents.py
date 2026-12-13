"""Integration tests for the incident + alert routers (F17)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers.board import BoardServiceRegistry, get_board_registry
from scf_api.services.incident_service import IncidentService
from scf_api.settings import Settings, get_settings
from scf_board.sql_service import SqlAlchemyBoardService
from scf_contracts import UserRole
from scf_contracts.incident import AlertProvider
from scf_contracts.incident import IncidentAlert as Alert
from scf_db.base import Base
from scf_db.models import Incident, IncidentAlert, PostmortemActionItem, Project, Task, Workspace
from scf_integrations.alerts import get_alert_adapter

TEST_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
TEST_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
PROJECT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c3")
OTHER_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a9")
OTHER_PROJECT = uuid.UUID("00000000-0000-0000-0000-0000000000c9")


def make_test_principal(
    *, role: UserRole = UserRole.MEMBER, workspace_id: uuid.UUID = TEST_WORKSPACE_ID
) -> Principal:
    return Principal(
        user_id=TEST_USER_ID,
        workspace_id=workspace_id,
        role=role,
        email="test-principal@scf.local",
        auth_method="test",
        scopes=["*"],
    )


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    """A database of two workspaces, each with its own project (#338)."""
    engine = create_engine(f"sqlite:///{tmp_path / 'incidents.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for ws, project in ((TEST_WORKSPACE_ID, PROJECT_ID), (OTHER_WORKSPACE_ID, OTHER_PROJECT)):
            session.add(Workspace(id=ws, name="W", slug=f"w-{ws.hex[-4:]}"))
            session.flush()
            session.add(Project(id=project, workspace_id=ws, name="P", key="P"))
        session.commit()
    yield engine
    engine.dispose()


WEBHOOK_SECRETS = {
    "pagerduty_webhook_secret": "pd-secret",
    "datadog_webhook_secret": "dd-secret",
    "sentry_webhook_secret": "sn-secret",
    "grafana_webhook_secret": "gf-secret",
}


def _build(
    engine: Engine,
    *,
    role: UserRole = UserRole.MEMBER,
    workspace_id: uuid.UUID = TEST_WORKSPACE_ID,
    with_secrets: bool = True,
) -> TestClient:
    """A replica of the API: an app of its own over the shared database."""
    app = create_app()
    app.dependency_overrides[get_current_principal] = lambda: make_test_principal(
        role=role, workspace_id=workspace_id
    )
    factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)

    def _session() -> Iterator[Session]:
        with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _session
    boards = BoardServiceRegistry(backend="db", session_factory=factory)
    app.dependency_overrides[get_board_registry] = lambda: boards
    if with_secrets:
        app.dependency_overrides[get_settings] = lambda: Settings(**WEBHOOK_SECRETS)
    return TestClient(app)


@pytest.fixture
def client(engine: Engine) -> Iterator[TestClient]:
    with _build(engine) as c:
        yield c


def _declare(client: TestClient, title: str = "DB outage") -> dict:
    resp = client.post(
        "/incidents",
        json={"project_id": str(PROJECT_ID), "title": title, "severity": "high"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_declare_list_get_timeline(client: TestClient) -> None:
    inc = _declare(client)
    assert inc["lifecycle_state"] == "incident_created"
    assert inc["state"] == "incident_created"

    listed = client.get("/incidents").json()
    assert len(listed) == 1

    detail = client.get(f"/incidents/{inc['id']}").json()
    assert detail["event_count"] >= 1

    timeline = client.get(f"/incidents/{inc['id']}/timeline").json()
    assert any(ev["kind"] == "state_change" for ev in timeline)


def _drive(client: TestClient, incident_id: str, event: str) -> dict:
    resp = client.post(f"/incidents/{incident_id}/events", json={"event": event})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_full_happy_path_to_postmortem(client: TestClient) -> None:
    inc = _declare(client)
    iid = inc["id"]
    _drive(client, iid, "incident_acknowledged")
    _drive(client, iid, "context_gathered")
    _drive(client, iid, "impact_assessed")
    # Propose a clean, low-blast remediation.
    plan = client.post(
        f"/incidents/{iid}/remediation",
        json={"steps": [{"id": "s1", "order": 1, "title": "tail logs", "action": "read_logs"}]},
    )
    assert plan.status_code == 200, plan.text
    assert plan.json()["offending_step_ids"] == []
    _drive(client, iid, "remediation_proposed")
    detail = _drive(client, iid, "remediation_approved")
    assert detail["lifecycle_state"] == "executing_runbook"
    _drive(client, iid, "runbook_completed")
    _drive(client, iid, "recovery_confirmed")
    pm_state = _drive(client, iid, "postmortem_requested")
    assert pm_state["lifecycle_state"] == "postmortem_created"
    closed = _drive(client, iid, "close")
    assert closed["lifecycle_state"] == "closed"

    pm = client.get(f"/incidents/{iid}/postmortem").json()
    assert pm["content_md"]
    assert len(pm["action_item_task_keys"]) >= 1


def test_blast_radius_exceeded_routes_to_needs_human_input(client: TestClient) -> None:
    inc = _declare(client)
    iid = inc["id"]
    _drive(client, iid, "incident_acknowledged")
    _drive(client, iid, "context_gathered")
    _drive(client, iid, "impact_assessed")
    plan = client.post(
        f"/incidents/{iid}/remediation",
        json={"steps": [{"id": "bad", "order": 1, "title": "deploy", "action": "deploy_prod"}]},
    ).json()
    assert plan["offending_step_ids"] == ["bad"]
    # The within edge cannot fire; the exceeded edge routes to needs_human_input.
    bad = client.post(f"/incidents/{iid}/events", json={"event": "remediation_proposed"})
    assert bad.status_code == 409
    esc = _drive(client, iid, "remediation_blast_radius_exceeded")
    assert esc["lifecycle_state"] == "needs_human_input"


def test_close_blocked_until_postmortem(client: TestClient) -> None:
    inc = _declare(client)
    iid = inc["id"]
    # Cannot close straight from incident_created.
    resp = client.post(f"/incidents/{iid}/events", json={"event": "close"})
    assert resp.status_code == 409


def test_viewer_cannot_declare_or_drive(engine: Engine) -> None:
    member = _build(engine, role=UserRole.MEMBER)
    inc = _declare(member)
    viewer = _build(engine, role=UserRole.VIEWER)
    # Viewer can read.
    assert viewer.get(f"/incidents/{inc['id']}").status_code == 200
    # Viewer cannot declare or drive.
    assert (
        viewer.post("/incidents", json={"project_id": str(PROJECT_ID), "title": "x"}).status_code
        == 403
    )
    assert (
        viewer.post(
            f"/incidents/{inc['id']}/events", json={"event": "incident_acknowledged"}
        ).status_code
        == 403
    )


def test_agent_runner_cannot_approve(engine: Engine) -> None:
    member = _build(engine, role=UserRole.MEMBER)
    inc = _declare(member)
    iid = inc["id"]
    for ev in ("incident_acknowledged", "context_gathered", "impact_assessed"):
        _drive(member, iid, ev)
    member.post(
        f"/incidents/{iid}/remediation",
        json={"steps": [{"id": "s1", "order": 1, "title": "logs", "action": "read_logs"}]},
    )
    _drive(member, iid, "remediation_proposed")
    # The agent-runner (lacks WRITE) cannot approve its own remediation.
    agent = _build(engine, role=UserRole.AGENT_RUNNER)
    resp = agent.post(f"/incidents/{iid}/events", json={"event": "remediation_approved"})
    assert resp.status_code == 403


def test_cross_workspace_404(engine: Engine) -> None:
    inc = _declare(_build(engine))
    client_b = _build(engine, workspace_id=OTHER_WORKSPACE_ID)
    assert client_b.get("/incidents").json() == []
    iid = inc["id"]
    for path in ("", "/timeline", "/remediation", "/postmortem"):
        assert client_b.get(f"/incidents/{iid}{path}").status_code == 404
    for path, body in (
        ("/events", {"event": "cancel"}),
        ("/remediation", {"steps": []}),
        ("/postmortem/publish", {}),
    ):
        assert client_b.post(f"/incidents/{iid}{path}", json=body).status_code == 404


# --------------------------------------------------------------------------- #
# Alert webhooks                                                               #
# --------------------------------------------------------------------------- #

WS = uuid.UUID("00000000-0000-0000-0000-0000000000a1")


def _webhook_url(provider: str, ws: uuid.UUID = WS, project: uuid.UUID = PROJECT_ID) -> str:
    return f"/integrations/alerts/{provider}/webhook?workspace_id={ws}&project_id={project}"


def _signed(provider: AlertProvider, body: bytes, secret: str) -> dict[str, str]:
    adapter = get_alert_adapter(provider)
    return {adapter.signature_header: adapter.sign(secret, body)}


def test_webhook_bad_signature_401(client: TestClient) -> None:
    body = b'{"id":"1","title":"x","priority":"P1","aggreg_key":"k"}'
    resp = client.post(
        _webhook_url("datadog"),
        content=body,
        headers={"X-Datadog-Signature": "deadbeef"},
    )
    assert resp.status_code == 401


def test_webhook_without_any_secret_401(engine: Engine) -> None:
    # #321: no secret answers as a wrong one does, so the answer tells nothing of the workspace.
    no_secret = _build(engine, with_secrets=False)
    body = b'{"id":"1","title":"x","priority":"P1","aggreg_key":"k"}'
    resp = no_secret.post(
        _webhook_url("datadog"),
        content=body,
        headers=_signed(AlertProvider.DATADOG, body, "dd-secret"),
    )
    assert resp.status_code == 401


def test_webhook_unknown_provider_404(client: TestClient) -> None:
    resp = client.post(_webhook_url("nagios"), content=b"{}")
    assert resp.status_code == 404


def test_webhook_creates_then_dedup_attaches_then_idempotent(client: TestClient) -> None:
    body = b'{"id":"e1","title":"High CPU","priority":"P1","aggreg_key":"svc:cpu"}'
    headers = {
        **_signed(AlertProvider.DATADOG, body, "dd-secret"),
        "X-Datadog-Delivery-Id": "del-1",
    }
    first = client.post(_webhook_url("datadog"), content=body, headers=headers)
    assert first.status_code == 202, first.text
    assert first.json()["status"] == "created_incident"

    # Same delivery id -> skipped idempotently, no new incident.
    again = client.post(_webhook_url("datadog"), content=body, headers=headers)
    assert again.status_code == 202
    assert again.json()["status"] == "skipped"

    # Different delivery, same dedup key, incident still open -> attached.
    headers2 = {
        **_signed(AlertProvider.DATADOG, body, "dd-secret"),
        "X-Datadog-Delivery-Id": "del-2",
    }
    attach = client.post(_webhook_url("datadog"), content=body, headers=headers2)
    assert attach.status_code == 202
    assert attach.json()["status"] == "attached"

    # Only one incident exists in the workspace.
    listed = client.get("/incidents").json()
    assert len(listed) == 1


def test_a_resolved_alert_opens_nothing_and_notes_an_open_incident(client: TestClient) -> None:
    # #901: Grafana's resolved webhook opened a new incident.
    def send(status: str, delivery: str) -> dict:
        body = (
            b'{"status":"%s","alerts":[{"status":"%s","fingerprint":"fp-901",'
            b'"labels":{"alertname":"Disk"}}]}' % (status.encode(), status.encode())
        )
        headers = {**_signed(AlertProvider.GRAFANA, body, "gf-secret"), "X-Request-Id": delivery}
        resp = client.post(_webhook_url("grafana"), content=body, headers=headers)
        assert resp.status_code == 202, resp.text
        return resp.json()

    assert send("resolved", "r-0") == {
        "status": "resolved",
        "incident_id": None,
        "incident_key": None,
    }
    assert client.get("/incidents").json() == []
    opened = send("firing", "f-1")
    assert opened["status"] == "created_incident"
    assert send("resolved", "r-1")["incident_id"] == opened["incident_id"]
    timeline = client.get(f"/incidents/{opened['incident_id']}/timeline").json()
    assert any("alert resolved" in str(event) for event in timeline)
    assert len(client.get("/incidents").json()) == 1


def test_manual_alert_creates_incident(client: TestClient) -> None:
    resp = client.post(
        "/integrations/alerts/manual",
        json={"project_id": str(PROJECT_ID), "title": "manual incident", "severity": "high"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["source"] == "manual"


# --------------------------------------------------------------------------- #
# Durable incidents (#613)                                                    #
# --------------------------------------------------------------------------- #


def _to_resolved(client: TestClient, iid: str) -> None:
    for event in ("incident_acknowledged", "context_gathered", "impact_assessed"):
        _drive(client, iid, event)
    client.post(
        f"/incidents/{iid}/remediation",
        json={"steps": [{"id": "s1", "order": 1, "title": "tail logs", "action": "read_logs"}]},
    )
    for event in (
        "remediation_proposed",
        "remediation_approved",
        "runbook_completed",
        "recovery_confirmed",
    ):
        _drive(client, iid, event)


def test_a_restart_and_another_replica_see_the_same_incident(engine: Engine) -> None:
    first = _build(engine)
    iid = _declare(first)["id"]
    _to_resolved(first, iid)

    # A second app over the same database carries the incident on from where the first left it.
    second = _build(engine)
    assert _drive(second, iid, "postmortem_requested")["lifecycle_state"] == "postmortem_created"
    assert second.post(f"/incidents/{iid}/postmortem/publish").status_code == 200

    for path in ("", "/timeline", "/remediation", "/postmortem"):
        seen = [c.get(f"/incidents/{iid}{path}") for c in (first, second, _build(engine))]
        assert [r.status_code for r in seen] == [200, 200, 200], path
        assert seen[0].json() == seen[1].json() == seen[2].json()
    timeline = first.get(f"/incidents/{iid}/timeline").json()
    assert [e["sequence"] for e in timeline] == list(range(1, len(timeline) + 1))
    assert first.get(f"/incidents/{iid}/postmortem").json()["status"] == "published"
    # A number is not given out again.
    assert _declare(_build(engine))["key"] == "INC-2"


def test_the_approved_plan_is_checked_again_by_the_replica_that_runs_it(engine: Engine) -> None:
    first = _build(engine)
    iid = _declare(first)["id"]
    for event in ("incident_acknowledged", "context_gathered", "impact_assessed"):
        _drive(first, iid, event)
    step = {"id": "s1", "order": 1, "title": "t", "action": "read_logs"}
    first.post(f"/incidents/{iid}/remediation", json={"steps": [step]})
    _drive(first, iid, "remediation_proposed")
    first.post(f"/incidents/{iid}/remediation", json={"steps": [{**step, "action": "deploy_prod"}]})

    refused = _build(engine).post(
        f"/incidents/{iid}/events", json={"event": "remediation_approved"}
    )
    assert refused.status_code == 409
    assert refused.json()["detail"]["offending_step_ids"] == ["s1"]
    assert first.get(f"/incidents/{iid}").json()["lifecycle_state"] != "executing_runbook"


def test_action_items_are_tasks_on_the_workspaces_board(engine: Engine) -> None:
    client = _build(engine)
    iid = _declare(client)["id"]
    _to_resolved(client, iid)
    _drive(client, iid, "postmortem_requested")

    keys = client.get(f"/incidents/{iid}/postmortem").json()["action_item_task_keys"]
    on_board = {t["key"]: t for t in _build(engine).get("/board/tasks").json()}
    assert keys and set(keys) <= set(on_board)
    assert all(on_board[k]["project_id"] == str(PROJECT_ID) for k in keys)
    with Session(engine) as session:
        linked = session.scalars(select(PostmortemActionItem.task_id)).all()
        assert set(linked) == set(session.scalars(select(Task.id).where(Task.key.in_(keys))))
    # Nothing of it is on another workspace's board.
    assert _build(engine, workspace_id=OTHER_WORKSPACE_ID).get("/board/tasks").json() == []


def test_the_board_cannot_move_an_incident_past_its_workflow(engine: Engine) -> None:
    client = _build(engine)
    made = _declare(client)
    body = {"title": "renamed", "project_id": str(PROJECT_ID), "state": "resolved"}
    patched = client.patch(f"/board/incidents/{made['id']}", json=body)
    assert patched.status_code == 200, patched.text
    seen = client.get(f"/incidents/{made['id']}").json()
    assert (seen["title"], seen["state"]) == ("renamed", "incident_created")


def _deliver(
    client: TestClient, delivery: str, ws: uuid.UUID = WS, project: uuid.UUID = PROJECT_ID
) -> dict:
    body = b'{"id":"e1","title":"High CPU","priority":"P1","aggreg_key":"svc:cpu"}'
    resp = client.post(
        _webhook_url("datadog", ws, project),
        content=body,
        headers={
            **_signed(AlertProvider.DATADOG, body, "dd-secret"),
            "X-Datadog-Delivery-Id": delivery,
        },
    )
    assert resp.status_code == 202, resp.text
    return resp.json()


def test_alert_dedup_survives_a_restart(engine: Engine) -> None:
    made = _deliver(_build(engine), "del-1")
    assert made["status"] == "created_incident"
    assert _deliver(_build(engine), "del-1")["status"] == "skipped"
    attached = _deliver(_build(engine), "del-2")
    assert (attached["status"], attached["incident_id"]) == ("attached", made["incident_id"])

    # Once the incident is over, the same alert opens another.
    _drive(_build(engine), made["incident_id"], "cancel")
    assert _deliver(_build(engine), "del-3")["status"] == "created_incident"
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Incident)) == 2
        assert session.scalar(select(func.count()).select_from(IncidentAlert)) == 3


def test_two_workspaces_may_receive_the_same_delivery_id(engine: Engine) -> None:
    client = _build(engine)
    assert _deliver(client, "del-1")["status"] == "created_incident"
    theirs = _deliver(client, "del-1", OTHER_WORKSPACE_ID, OTHER_PROJECT)
    assert theirs["status"] == "created_incident"


def test_a_webhook_naming_another_workspaces_project_makes_nothing(engine: Engine) -> None:
    client = _build(engine)
    body = b'{"id":"e1","title":"High CPU","priority":"P1","aggreg_key":"svc:cpu"}'
    resp = client.post(
        _webhook_url("datadog", WS, OTHER_PROJECT),
        content=body,
        headers=_signed(AlertProvider.DATADOG, body, "dd-secret"),
    )
    assert resp.status_code == 404
    assert client.get("/incidents").json() == []


@pytest.fixture
def pg_tables(pg_engine: Engine) -> Iterator[Engine]:
    """The session's Postgres with the tables, dropped again: later tests count rows."""
    Base.metadata.create_all(pg_engine)
    yield pg_engine
    Base.metadata.drop_all(pg_engine)


@pytest.mark.postgres
def test_an_alert_two_replicas_receive_at_once_opens_one_incident(pg_tables: Engine) -> None:
    factory = sessionmaker(bind=pg_tables, expire_on_commit=False, class_=Session)
    ws, project = uuid.uuid4(), uuid.uuid4()
    with factory() as session:
        session.add(Workspace(id=ws, name="W", slug=f"w-{ws.hex[:8]}"))
        session.flush()
        session.add(Project(id=project, workspace_id=ws, name="P", key="P"))
        session.commit()
    board = SqlAlchemyBoardService(factory, ws)

    def receive(n: int) -> str:
        alert = Alert(
            provider=AlertProvider.DATADOG,
            dedup_key="svc:cpu",
            title="High CPU",
            delivery_id=f"d{n}",
        )
        with factory() as session:
            return IncidentService(session, ws, board=board).ingest_alert(
                alert=alert, project_id=project
            )[1]

    def note(_: int) -> None:
        with factory() as session:
            service = IncidentService(session, ws, board=board)
            service.link_deployment(service.list()[0].id, None)

    with ThreadPoolExecutor(4) as pool:
        got = list(pool.map(receive, range(8)))
        list(pool.map(note, range(8)))
    assert sorted(got) == ["attached"] * 7 + ["created_incident"]
    with factory() as session:
        service = IncidentService(session, ws, board=board)
        (incident,) = service.list()
        timeline = service.timeline(incident.id)
        assert [e.sequence for e in timeline] == list(range(1, len(timeline) + 1))
