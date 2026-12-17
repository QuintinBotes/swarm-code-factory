"""The scheduled benchmark checks' routes (#627): setting, results, accepting a baseline."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime

import pytest
from conftest import OTHER_WS_ID, WS_ID
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers.benchmarks import get_benchmark_service
from scf_api.services.benchmark_service import BenchmarkService
from scf_api.settings import Settings
from scf_contracts import UserRole
from scf_db.benchmark_checks import SCHEDULED
from scf_db.models import AuditLog, Workspace
from scf_db.models.benchmark import BenchmarkSubmission, BenchmarkSuite, SelfEvalBaseline

Client = Callable[..., TestClient]


@pytest.fixture
def client(session_factory: sessionmaker[Session], service: BenchmarkService) -> Iterator[Client]:
    with session_factory() as session:
        session.add(Workspace(id=WS_ID, name="w", slug="w"))
        session.commit()

    def make(
        role: UserRole = UserRole.ADMIN, *, decides: bool = True, workspace_id: uuid.UUID = WS_ID
    ) -> TestClient:
        app = create_app(Settings())
        principal = Principal(
            user_id=uuid.uuid4(),
            workspace_id=workspace_id,
            role=role,
            email="a@scf.local",
            auth_method="test",
            scopes=["*"],
            decides=decides,
        )
        app.dependency_overrides[get_current_principal] = lambda: principal
        app.dependency_overrides[get_benchmark_service] = lambda: service

        def db() -> Iterator[Session]:
            with session_factory() as session:
                yield session

        app.dependency_overrides[get_db] = db
        return TestClient(app)

    yield make


def _flagged_check(factory: sessionmaker[Session]) -> uuid.UUID:
    with factory() as session:
        suite = BenchmarkSuite(
            slug="forge-factory-bench", version="1.0.0", title="t", task_count=2, content_hash="h"
        )
        session.add(suite)
        session.flush()
        session.add(
            SelfEvalBaseline(
                workspace_id=WS_ID,
                benchmark_suite_id=suite.id,
                baseline_rate=1.0,
                resolved=2,
                total=2,
            )
        )
        check = BenchmarkSubmission(
            benchmark_suite_id=suite.id,
            suite_content_hash="h",
            workspace_id=WS_ID,
            submitter_name="SCF",
            model_label="model-b",
            agent_mode=SCHEDULED,
            config={"models": {"builder": "model-b"}, "policy_digest": "pd", "baseline_rate": 1.0},
            scores={"cases": [{"outcome": "resolved"}, {"outcome": "not_resolved"}]},
            composite_score=0.5,
            status="flagged",
            submitted_at=datetime.now(UTC),
        )
        session.add(check)
        session.commit()
        return check.id


def test_off_by_default_and_only_a_person_admin_turns_it_on(client: Client) -> None:
    body = client(UserRole.MEMBER).get("/benchmarks/schedule").json()
    assert body["schedule"] == {"enabled": False, "interval_days": 7, "margin": 0.15}
    assert body["promotion_hold"] is None
    on = {"enabled": True, "interval_days": 7, "margin": 0.1}
    assert client(UserRole.MEMBER).put("/benchmarks/schedule", json=on).status_code == 403
    assert client(decides=False).put("/benchmarks/schedule", json=on).status_code == 403
    assert client().put("/benchmarks/schedule", json={"margin": 0.9}).status_code == 422
    resp = client().put("/benchmarks/schedule", json=on)
    assert resp.status_code == 200 and resp.json()["schedule"] == on


def test_a_flagged_check_holds_promotion_until_its_result_is_accepted(
    client: Client, session_factory: sessionmaker[Session]
) -> None:
    check_id = _flagged_check(session_factory)
    body = client(UserRole.MEMBER).get("/benchmarks/schedule").json()
    assert body["promotion_hold"].startswith("benchmark_regression")
    [check] = body["checks"]
    assert (check["status"], check["models"], check["policy_digest"]) == (
        "flagged",
        {"builder": "model-b"},
        "pd",
    )
    # Never through the submission routes: it is no leaderboard entry.
    assert client().get(f"/benchmarks/submissions/{check_id}").status_code == 404

    url = "/benchmarks/forge-factory-bench/1.0.0/baseline"
    stranger = client(workspace_id=OTHER_WS_ID)
    assert stranger.post(url).status_code == 404  # another workspace's check is never reached
    assert stranger.get("/benchmarks/schedule").json()["checks"] == []
    assert client(decides=False).post(url).status_code == 403
    resp = client().post(url)
    assert resp.status_code == 200 and resp.json()["promotion_hold"] is None
    with session_factory() as session:
        assert session.scalars(select(SelfEvalBaseline.baseline_rate)).one() == 0.5
        assert session.scalars(
            select(AuditLog).where(AuditLog.action == "benchmark.baseline_accepted")
        ).one()


def test_an_external_submission_cannot_claim_to_be_a_scheduled_check(client: Client) -> None:
    resp = client().post(
        "/benchmarks/fixture/1.0.0/submissions",
        json={
            "submitter_name": "x",
            "model_label": "m",
            "agent_mode": SCHEDULED,
            "claimed": {"composite": 1.0, "metrics": {}, "categories": {}},
            "bundles": [],
        },
    )
    assert resp.status_code == 422
