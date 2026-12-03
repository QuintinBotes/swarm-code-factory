"""``GET /observability/analytics/outcomes``: the caller's most recent change verdicts,
newest landed first, with nothing from another workspace and no field that names a
person (#228)."""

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
from scf_api.routers.observability import get_outcome_store
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import AgentRun, ChangeOutcome, ChangeVerdict, Workspace
from scf_obs.outcome import SqlOutcomeStore

WS = uuid.UUID("00000000-0000-0000-0000-0000000228a1")
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000228a2")
T0 = datetime(2026, 7, 1, 9, tzinfo=UTC)


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sf() as session:
        session.add_all(
            [Workspace(id=WS, name="A", slug="o228a"), Workspace(id=WS2, name="B", slug="o228b")]
        )
        session.flush()
        for ws, numbers in ((WS, range(1, 13)), (WS2, [99])):
            for number in numbers:
                run = AgentRun(workspace_id=ws)
                session.add(run)
                session.flush()
                change = ChangeOutcome(
                    workspace_id=ws,
                    agent_run_id=run.id,
                    repo_full_name="o/r",
                    pr_number=number,
                    outcome="landed",
                    outcome_at=T0 + timedelta(hours=number),
                )
                session.add(change)
                session.flush()
                session.add(
                    ChangeVerdict(
                        workspace_id=ws,
                        change_outcome_id=change.id,
                        verdict="failed",
                        decided_at=T0 + timedelta(days=2),
                        evidence=[{"signal": "reverted", "at": None, "ref": "#5"}],
                        history=[
                            {
                                "verdict": "pending",
                                "decided_at": T0.isoformat(),
                                "evidence": [{"signal": "window_open", "at": None, "ref": None}],
                            }
                        ],
                    )
                )
        session.commit()
    yield sf
    engine.dispose()


@pytest.fixture
def client(factory: sessionmaker[Session]) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_outcome_store] = lambda: SqlOutcomeStore(factory)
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


def test_the_route_returns_the_ten_newest_verdicts_of_this_workspace(client) -> None:
    resp = client.get("/observability/analytics/outcomes")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [v["pr_number"] for v in body] == list(range(12, 2, -1))  # 99 is WS2's
    first = body[0]
    assert (first["verdict"], first["evidence"][0]["signal"]) == ("failed", "reverted")
    assert [h["verdict"] for h in first["history"]] == ["pending"]
    person = {"user", "author", "initiated_by", "approver", "email", "login", "actor"}
    assert not person & set(first)


def test_the_route_takes_a_limit_within_bounds(client) -> None:
    resp = client.get("/observability/analytics/outcomes", params={"limit": 3})
    assert [v["pr_number"] for v in resp.json()] == [12, 11, 10]
    assert client.get("/observability/analytics/outcomes", params={"limit": 0}).status_code == 422
