"""``GET /observability/analytics/lead-time``: decomposed lead time for the caller's
workspace only, with no field that names a person (#227)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers.observability import get_lead_time_reader
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import AgentRun, ChangeOutcome, Project, Workspace
from scf_db.models.deployment import Deployment, Environment, EnvironmentPipeline
from scf_obs.analytics.lead_time import SqlLeadTimeReader

WS = uuid.UUID("00000000-0000-0000-0000-0000000227a1")
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000227a2")
T0 = datetime(2026, 7, 1, 9, tzinfo=UTC)
H = timedelta(hours=1)


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sf() as session:
        for ws, number in ((WS, 7), (WS2, 8)):
            session.add(Workspace(id=ws, name=str(number), slug=f"lt{number}"))
            project = Project(workspace_id=ws, name="P", key=f"LT{number}")
            run = AgentRun(workspace_id=ws)
            session.add_all([project, run])
            session.flush()
            pipeline = EnvironmentPipeline(workspace_id=ws, project_id=project.id, repo_id="o/r")
            session.add(pipeline)
            session.flush()
            env = Environment(workspace_id=ws, pipeline_id=pipeline.id, name="prod", rank=0)
            session.add(env)
            session.flush()
            session.add_all(
                [
                    ChangeOutcome(
                        workspace_id=ws,
                        agent_run_id=run.id,
                        repo_full_name="o/r",
                        pr_number=number,
                        outcome="landed",
                        outcome_at=T0 + 2 * H,
                        first_commit_at=T0,
                    ),
                    Deployment(
                        workspace_id=ws,
                        project_id=project.id,
                        pipeline_id=pipeline.id,
                        environment_id=env.id,
                        environment_name="prod",
                        repo_id="o/r",
                        commit_sha="a" * 40,
                        state="succeeded",
                        initiated_by="someone@example.test",
                        agent_run_id=run.id,
                        requested_at=T0 + 3 * H,
                        started_at=T0 + 3 * H,
                        finished_at=T0 + 4 * H,
                    ),
                ]
            )
        session.commit()
    yield sf
    engine.dispose()


@pytest.fixture
def client(factory: sessionmaker[Session]) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_lead_time_reader] = lambda: SqlLeadTimeReader(factory)
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=uuid.uuid4(),
        workspace_id=WS,
        role=UserRole.VIEWER,
        email="reader@scf.test",
        auth_method="test",
        scopes=["*"],
    )
    with TestClient(app) as tc:
        yield tc


def test_the_route_decomposes_lead_time_for_the_callers_workspace_only(client) -> None:
    resp = client.get(
        "/observability/analytics/lead-time",
        params={"from": "2026-07-01T00:00:00Z", "to": "2026-07-02T00:00:00Z"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["measured"], body["unmeasured"]) == (1, 0)
    assert body["lead_time_seconds"] == 4 * 3600
    assert (body["waiting_seconds"], body["active_seconds"]) == (3600, 3 * 3600)
    (change,) = body["changes"]
    assert change["pr_number"] == 7  # WS2's change 8 is not served
    person = {"user", "author", "initiated_by", "approver", "email", "login", "actor"}
    assert not person & (set(body) | set(change))
    assert "someone@example.test" not in resp.text


def test_a_window_without_a_landing_reports_nothing(client) -> None:
    resp = client.get("/observability/analytics/lead-time", params={"from": "2026-08-01T00:00:00Z"})
    assert resp.json() == {
        "measured": 0,
        "unmeasured": 0,
        "lead_time_seconds": None,
        "waiting_seconds": None,
        "active_seconds": None,
        "changes": [],
    }
