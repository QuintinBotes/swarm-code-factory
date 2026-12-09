"""An incident names the deployment that caused it, and the outcome sweep reads it (#483)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers.incidents import IncidentServiceRegistry, get_incident_registry
from scf_api.settings import Settings, get_settings
from scf_contracts import UserRole
from scf_contracts.incident import AlertProvider
from scf_db.base import Base
from scf_db.models import AgentRun, ChangeOutcome, ChangeVerdict, Project, Workspace
from scf_db.models.deployment import Deployment, Environment, EnvironmentPipeline
from scf_db.models.planning import Incident
from scf_integrations.alerts import get_alert_adapter
from scf_obs.outcome.verdict import SqlOutcomeStore

WS = uuid.UUID("00000000-0000-0000-0000-0000000004a1")
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-0000000004a2")
T0 = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def engine() -> Iterator[Engine]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


def _world(session: Session, workspace_id: uuid.UUID) -> dict[str, Any]:
    session.add(Workspace(id=workspace_id, name="W", slug=f"w-{workspace_id.hex[-6:]}"))
    project = Project(workspace_id=workspace_id, name="P", key=f"P{workspace_id.hex[-3:]}")
    session.add(project)
    session.flush()
    pipeline = EnvironmentPipeline(workspace_id=workspace_id, project_id=project.id, repo_id="o/r")
    session.add(pipeline)
    session.flush()
    envs = {}
    for rank, name in enumerate(("staging", "prod")):
        envs[name] = Environment(
            workspace_id=workspace_id, pipeline_id=pipeline.id, name=name, rank=rank
        )
        session.add(envs[name])
    session.flush()
    return {"ws": workspace_id, "project": project.id, "pipeline": pipeline.id, "envs": envs}


def _deploy(
    session: Session,
    world: dict[str, Any],
    *,
    env: str = "prod",
    finished: datetime = T0,
    state: str = "succeeded",
    run: uuid.UUID | None = None,
) -> uuid.UUID:
    dep = Deployment(
        workspace_id=world["ws"],
        project_id=world["project"],
        pipeline_id=world["pipeline"],
        environment_id=world["envs"][env].id,
        environment_name=env,
        repo_id="o/r",
        commit_sha="a" * 40,
        initiated_by="agent",
        state=state,
        health_status="passing",
        finished_at=finished,
        agent_run_id=run,
    )
    session.add(dep)
    session.flush()
    return dep.id


@pytest.fixture
def worlds(engine: Engine) -> tuple[dict[str, Any], dict[str, Any]]:
    with Session(engine, expire_on_commit=False) as session:
        mine, theirs = _world(session, WS), _world(session, OTHER_WS)
        session.commit()
    return mine, theirs


@pytest.fixture
def client(engine: Engine, worlds: Any) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=uuid.uuid4(),
        workspace_id=WS,
        role=UserRole.MEMBER,
        email="member@example.test",
        auth_method="test",
        scopes=["*"],
    )
    registry = IncidentServiceRegistry()
    app.dependency_overrides[get_incident_registry] = lambda: registry
    app.dependency_overrides[get_db] = lambda: Session(engine)
    app.dependency_overrides[get_settings] = lambda: Settings(grafana_webhook_secret="gf-secret")
    with TestClient(app) as c:
        yield c


def _row(engine: Engine, incident_id: str) -> Incident | None:
    with Session(engine) as session:
        return session.get(Incident, uuid.UUID(incident_id))


def _grafana(client: TestClient, project: uuid.UUID, delivery: str, **query: Any) -> Any:
    body = json.dumps(
        {"alerts": [{"fingerprint": delivery, "labels": {"alertname": "5xx", "service": "o/r"}}]}
    ).encode()
    adapter = get_alert_adapter(AlertProvider.GRAFANA)
    return client.post(
        "/integrations/alerts/grafana/webhook",
        params={"workspace_id": str(WS), "project_id": str(project), **query},
        content=body,
        headers={adapter.signature_header: adapter.sign("gf-secret", body)},
    )


# AC-1 ------------------------------------------------------------------------ #


def test_declaring_names_a_deployment_and_refuses_another_workspaces(
    client: TestClient, engine: Engine, worlds: Any
) -> None:
    mine, theirs = worlds
    with Session(engine) as session:
        own, foreign = _deploy(session, mine), _deploy(session, theirs)
        session.commit()
    body = {"project_id": str(mine["project"]), "title": "errors"}

    refused = client.post("/incidents", json={**body, "deployment_id": str(foreign)})
    assert (refused.status_code, refused.json()["detail"]) == (404, "deployment not found")
    assert client.get("/incidents").json() == []

    made = client.post("/incidents", json={**body, "deployment_id": str(own)})
    assert made.status_code == 201, made.text
    view = made.json()
    assert (view["deployment_id"], view["deployment_inferred"]) == (str(own), False)
    row = _row(engine, view["id"])
    assert row is not None and (row.deployment_id, row.deployment_inferred) == (own, False)


def test_the_alert_webhook_names_a_deployment_and_refuses_another_workspaces(
    client: TestClient, engine: Engine, worlds: Any
) -> None:
    mine, theirs = worlds
    with Session(engine) as session:
        own, foreign = _deploy(session, mine), _deploy(session, theirs)
        session.commit()

    refused = _grafana(client, mine["project"], "a1", deployment_id=str(foreign))
    assert refused.status_code == 404
    assert client.get("/incidents").json() == []

    made = _grafana(client, mine["project"], "a1", deployment_id=str(own))
    assert made.status_code == 202 and made.json()["status"] == "created_incident"
    row = _row(engine, made.json()["incident_id"])
    assert row is not None and (row.deployment_id, row.deployment_inferred) == (own, False)


# AC-2 ------------------------------------------------------------------------ #


def test_an_alert_naming_service_and_environment_links_the_latest_succeeded_deployment(
    client: TestClient, engine: Engine, worlds: Any
) -> None:
    mine, _ = worlds
    with Session(engine) as session:
        _deploy(session, mine, finished=T0)
        latest = _deploy(session, mine, finished=T0 + timedelta(hours=1))
        _deploy(session, mine, finished=T0 + timedelta(hours=2), state="failed")
        _deploy(session, mine, env="staging", finished=T0 + timedelta(hours=3))
        session.commit()

    made = _grafana(client, mine["project"], "b1", environment="prod")
    assert made.status_code == 202, made.text
    incident_id = made.json()["incident_id"]
    view = client.get(f"/incidents/{incident_id}").json()
    assert (view["deployment_id"], view["deployment_inferred"]) == (str(latest), True)
    row = _row(engine, incident_id)
    assert row is not None and (row.deployment_id, row.deployment_inferred) == (latest, True)
    timeline = client.get(f"/incidents/{incident_id}/timeline").json()
    assert {"deployment_id": str(latest), "inferred": True} in [e["data"] for e in timeline]

    manual = client.post(
        "/integrations/alerts/manual",
        json={
            "project_id": str(mine["project"]),
            "title": "slow",
            "service": "o/r",
            "environment": "prod",
        },
    )
    assert manual.status_code == 201, manual.text
    assert (manual.json()["deployment_id"], manual.json()["deployment_inferred"]) == (
        str(latest),
        True,
    )

    unknown = _grafana(client, mine["project"], "b2", environment="nowhere")
    assert _row(engine, unknown.json()["incident_id"]) is None  # nothing to link


# AC-3 ------------------------------------------------------------------------ #


def test_a_linked_incident_fails_the_verdict_and_unlinking_reverts_it(
    client: TestClient, engine: Engine, worlds: Any
) -> None:
    mine, _ = worlds
    now = datetime.now(UTC)
    with Session(engine) as session:
        run = AgentRun(workspace_id=WS)
        session.add(run)
        session.flush()
        session.add(
            ChangeOutcome(
                workspace_id=WS,
                agent_run_id=run.id,
                repo_full_name="o/r",
                pr_number=1,
                outcome="landed",
                outcome_at=now - timedelta(days=2),
            )
        )
        dep = _deploy(session, mine, finished=now - timedelta(days=1), run=run.id)
        session.commit()
    store = SqlOutcomeStore(sessionmaker(bind=engine, expire_on_commit=False))

    def verdict() -> ChangeVerdict:
        with Session(engine) as session:
            return session.scalars(select(ChangeVerdict)).one()

    store.sweep()
    assert verdict().verdict == "pending"

    made = client.post(
        "/incidents",
        json={"project_id": str(mine["project"]), "title": "errors", "deployment_id": str(dep)},
    )
    assert made.status_code == 201, made.text
    store.sweep()
    failed = verdict()
    assert (failed.verdict, [e["signal"] for e in failed.evidence]) == ("failed", ["incident"])

    unlinked = client.put(
        f"/incidents/{made.json()['id']}/deployment", json={"deployment_id": None}
    )
    assert unlinked.status_code == 200 and unlinked.json()["deployment_id"] is None
    store.sweep()
    reverted = verdict()
    assert reverted.verdict == "pending"
    assert [h["verdict"] for h in reverted.history] == ["pending", "failed"]
    assert store.sweep() == 0  # settled again until something changes
