"""The per-change cost routes (#229): per change, per project and per workspace."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_api.main import create_app
from scf_api.routers.cost import get_change_cost_reader, get_scope_resolver
from scf_api.services.cost_service import SqlScopeResolver
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    ApprovalGate,
    ApprovalRequest,
    ApprovalStatus,
    ChangeOutcome,
    CostEvent,
    CostEventKind,
    ModelPrice,
    Project,
    RunStatus,
    Task,
    Workspace,
)
from scf_obs.cost.per_change import SqlChangeCostReader

#: conftest's test workspace.
WS = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
OTHER = uuid.UUID("00000000-0000-0000-0000-0000000229b2")
T0 = datetime.now(UTC) - timedelta(days=3)

#: Keys that would identify a person; none may appear anywhere in a response.
PERSON_KEYS = {"user_id", "actor", "decided_by", "decided_by_id", "requested_by", "email"}


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    engine.dispose()


@pytest.fixture
def client(
    authenticate_app: Callable[..., FastAPI], factory: sessionmaker[Session]
) -> Iterator[TestClient]:
    app = create_app()
    authenticate_app(app)
    app.dependency_overrides[get_change_cost_reader] = lambda: SqlChangeCostReader(factory)
    app.dependency_overrides[get_scope_resolver] = lambda: SqlScopeResolver(factory)
    with TestClient(app) as c:
        yield c


def _seed(factory: sessionmaker[Session], workspace_id: uuid.UUID) -> dict[str, Any]:
    """One landed change with priced and unpriced usage, a review and an undelivered run."""
    with factory() as session:
        session.add(Workspace(id=workspace_id, name="W", slug=f"w-{workspace_id.hex}"))
        price = ModelPrice(provider="anthropic", model="m", effective_from=T0)
        project = Project(workspace_id=workspace_id, name="P", key=f"P{workspace_id.hex[:4]}")
        session.add_all([price, project])
        session.flush()
        task = Task(workspace_id=workspace_id, project_id=project.id, key="P-1", title="t")
        session.add(task)
        session.flush()
        runs = []
        for status in (RunStatus.SUCCEEDED, RunStatus.FAILED):
            run = AgentRun(
                workspace_id=workspace_id,
                status=status,
                inputs={"task_id": str(task.id)} if status is RunStatus.SUCCEEDED else {},
                created_at=T0,
                completed_at=T0 + timedelta(hours=1),
            )
            session.add(run)
            session.flush()
            runs.append(run)
        landed, failed = runs
        outcome = ChangeOutcome(
            workspace_id=workspace_id,
            agent_run_id=landed.id,
            repo_full_name="org/api",
            pr_number=7,
            outcome="landed",
            outcome_at=T0 + timedelta(hours=2),
        )
        session.add(outcome)
        session.add(
            ApprovalRequest(
                workspace_id=workspace_id,
                agent_run_id=landed.id,
                gate=ApprovalGate.PR,
                status=ApprovalStatus.APPROVED,
                requested_by="someone@example.com",
                created_at=T0 + timedelta(hours=1),
                decided_at=T0 + timedelta(hours=1, minutes=10),
            )
        )
        for run, usd, priced in ((landed, "2.5", True), (landed, "0", False), (failed, "1", True)):
            session.add(
                CostEvent(
                    workspace_id=workspace_id,
                    agent_run_id=run.id,
                    kind=CostEventKind.COMPLETION,
                    provider="anthropic",
                    model="m",
                    prompt_tokens=40,
                    cost_usd=Decimal(usd),
                    price_id=price.id if priced else None,
                    request_id=uuid.uuid4().hex,
                    occurred_at=T0,
                )
            )
        session.commit()
        return {"change_id": outcome.id, "project_id": project.id}


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _keys(v)}
    return set()


def test_one_change_is_itemised_with_unmeasured_parts_marked(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    ids = _seed(factory, WS)

    resp = client.get(f"/cost/changes/{ids['change_id']}")

    assert resp.status_code == 200
    body = resp.json()
    assert Decimal(body["total_usd"]) == Decimal("2.5")
    assert Decimal(body["model_usage"]["cost_usd"]) == Decimal("2.5")
    assert Decimal(body["rework"]["cost_usd"]) == 0
    assert body["ci_compute"] == {
        "status": "not_measured",
        "cost_usd": None,
        "reason": "SCF holds no billable CI duration",
    }
    assert body["review"]["elapsed_seconds"] == 600
    assert body["unpriced"] == {"calls": 1, "estimated_tokens": 40}
    assert body["excludes_unpriced"] is True
    assert not _keys(body) & PERSON_KEYS


def test_another_workspaces_change_and_project_are_404(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    foreign = _seed(factory, OTHER)

    assert client.get(f"/cost/changes/{foreign['change_id']}").status_code == 404
    assert client.get(f"/cost/changes/{uuid.uuid4()}").status_code == 404
    assert (
        client.get("/cost/changes", params={"project_id": str(foreign["project_id"])}).status_code
        == 404
    )


def test_cost_per_workspace_and_per_project(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    ids = _seed(factory, WS)

    workspace = client.get("/cost/changes").json()
    project = client.get("/cost/changes", params={"project_id": str(ids["project_id"])}).json()

    assert [c["change_id"] for c in workspace["changes"]] == [str(ids["change_id"])]
    assert Decimal(workspace["undelivered_usd"]) == Decimal("1")
    assert Decimal(workspace["total_usd"]) == Decimal("3.5")
    assert workspace["excludes_unpriced"] is True
    # The failed run names no task, so it belongs to no project.
    assert [c["change_id"] for c in project["changes"]] == [str(ids["change_id"])]
    assert Decimal(project["total_usd"]) == Decimal("2.5")
    assert not (_keys(workspace) | _keys(project)) & PERSON_KEYS
