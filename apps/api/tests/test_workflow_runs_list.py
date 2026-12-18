"""``GET /workflow/runs`` (#616): the workspace's governed runs, newest first."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scf_api.deps import Principal
from scf_api.main import create_app
from scf_contracts import UserRole
from scf_db.models import (
    AgentRun,
    CostEvent,
    ModelPrice,
    SubAgentRun,
    Task,
    WorkflowRun,
    WorkflowStationVisit,
)

WS = uuid.UUID("00000000-0000-0000-0000-0000000006a1")
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-0000000006a2")
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


@pytest.fixture
def client(authenticate_app: Callable[..., FastAPI], workflow_db) -> TestClient:
    app = workflow_db.install(create_app())
    viewer = Principal(
        user_id=uuid.uuid4(),
        workspace_id=WS,
        role=UserRole.VIEWER,
        email="viewer@acme.test",
        auth_method="test",
        scopes=["*"],
    )
    authenticate_app(app, viewer)
    return TestClient(app)


def _seed(
    workflow_db,
    *,
    minute: int = 0,
    workspace_id: uuid.UUID = WS,
    targets: list[dict[str, Any]] | None = None,
    **run: Any,
) -> uuid.UUID:
    task_id = workflow_db.seed_task(workspace_id)
    at = T0 + timedelta(minutes=minute)
    with workflow_db.factory() as session:
        if targets is not None:
            session.get(Task, task_id).repo_targets = targets
        row = WorkflowRun(
            workspace_id=workspace_id, task_id=task_id, created_at=at, started_at=at, **run
        )
        session.add(row)
        session.commit()
        return row.id


def _ids(client: TestClient, **params: Any) -> list[str]:
    resp = client.get("/workflow/runs", params=params)
    assert resp.status_code == 200, resp.text
    return [item["id"] for item in resp.json()["items"]]


def test_runs_page_newest_first(client: TestClient, workflow_db) -> None:
    seeded = [str(_seed(workflow_db, minute=m)) for m in range(5)]
    # Two runs created at the same moment: the id breaks the tie, so no page repeats one.
    seeded.append(str(_seed(workflow_db, minute=2)))
    seen: list[str] = []
    params: dict[str, Any] = {"limit": 2}
    for _ in range(3):
        body = client.get("/workflow/runs", params=params).json()
        seen += [item["id"] for item in body["items"]]
        params["cursor"] = body["next_cursor"]
    assert params["cursor"] is None
    assert len(seen) == 6
    assert set(seen) == set(seeded)
    assert (seen[0], seen[-1]) == (seeded[4], seeded[0])


@pytest.mark.parametrize("cursor", ["x", "2026-12-01T09:00:00+00:00|x", "|"])
def test_a_bad_cursor_is_refused(client: TestClient, cursor: str) -> None:
    assert client.get("/workflow/runs", params={"cursor": cursor}).status_code == 422


def test_runs_filter_by_state_and_active(client: TestClient, workflow_db) -> None:
    building = str(_seed(workflow_db, current_state="executing", status="running"))
    paused = str(
        _seed(workflow_db, minute=1, current_state="needs_human_input", status="escalated")
    )
    closed = str(_seed(workflow_db, minute=2, current_state="closed", status="succeeded"))
    assert _ids(client) == [closed, paused, building]
    assert _ids(client, state="executing") == [building]
    assert _ids(client, active=True) == [paused, building]
    assert _ids(client, active=False) == [closed]


def test_runs_filter_by_repository(client: TestClient, workflow_db) -> None:
    widgets = str(_seed(workflow_db, targets=[{"repo": "Acme/Widgets"}]))
    _seed(workflow_db, minute=1, targets=[{"repo": "acme/widgets-extra"}])
    _seed(workflow_db, minute=2)
    both = [{"repo": "acme/widgets"}, {"repo": "acme/api", "role": "primary"}]
    several = str(_seed(workflow_db, minute=3, targets=both))
    assert _ids(client, repository="acme/widgets") == [several, widgets]
    assert _ids(client, repository="acme/widget_") == []  # not a pattern
    items = client.get("/workflow/runs", params={"repository": "acme/widgets"}).json()["items"]
    assert [i["repository"] for i in items] == ["acme/api", "Acme/Widgets"]


def test_a_run_carries_its_attempts_and_cost(client: TestClient, workflow_db) -> None:
    run_id = _seed(workflow_db, current_state="executing", status="running")
    quiet = _seed(workflow_db, minute=-1)
    price = uuid.uuid4()
    with workflow_db.factory() as session:
        session.add(ModelPrice(id=price, provider="p", model="m", effective_from=T0))
        first, second, reviewer = (
            AgentRun(workspace_id=WS, workflow_run_id=run_id, role=role)
            for role in ("primary", "primary", "reviewer")
        )
        helper, stray = AgentRun(workspace_id=WS), AgentRun(workspace_id=WS)
        session.add_all([first, second, reviewer, helper, stray])
        session.flush()
        session.add(
            SubAgentRun(
                workspace_id=WS,
                parent_agent_run_id=first.id,
                agent_run_id=helper.id,
                role="coder",
            )
        )
        calls = [
            (first.id, None, "0.50", price),
            (reviewer.id, None, "0.25", price),
            (helper.id, None, "0.10", price),
            (None, run_id, "0.05", price),
            (second.id, run_id, "0", None),
            (stray.id, None, "9.00", price),
        ]
        for n, (agent_run_id, workflow_run_id, usd, price_id) in enumerate(calls):
            session.add(
                CostEvent(
                    workspace_id=WS,
                    agent_run_id=agent_run_id,
                    workflow_run_id=workflow_run_id,
                    kind="completion",
                    provider="p",
                    model="m",
                    cost_usd=Decimal(usd),
                    price_id=price_id,
                    request_id=str(n),
                    occurred_at=T0,
                )
            )
        session.commit()
    items = {i["id"]: i for i in client.get("/workflow/runs").json()["items"]}
    item = items[str(run_id)]
    assert item["attempts"] == 2  # a reviewer's run is not an attempt
    assert item["cost_usd"] == pytest.approx(0.90)
    assert item["unpriced_calls"] == 1
    assert item["title"] == "workflow task"
    assert item["started_at"] == "2026-12-01T09:00:00Z"
    # Nothing recorded is not a cost of zero (ADR-0007).
    assert (items[str(quiet)]["cost_usd"], items[str(quiet)]["attempts"]) == (None, 0)


@pytest.mark.parametrize(
    ("state", "context", "station"),
    [
        ("created", {}, "spec"),
        ("plan_review", {}, "plan"),
        ("executing", {}, "build"),
        ("verifying", {}, "verify"),
        ("awaiting_review", {}, "review"),
        ("closed", {}, "done"),
        ("needs_human_input", {"transitions": [{"from_state": "verifying"}]}, "verify"),
        (
            "cancelled",
            {"transitions": [{"from_state": "executing"}, {"from_state": "needs_human_input"}]},
            "build",
        ),
        ("failed", {}, None),
        ("triage", {"dsl_version": "2"}, "triage"),
    ],
)
def test_a_run_names_its_station(
    client: TestClient, workflow_db, state: str, context: dict[str, Any], station: str | None
) -> None:
    _seed(workflow_db, current_state=state, context=context)
    (item,) = client.get("/workflow/runs").json()["items"]
    assert (item["state"], item["station"]) == (state, station)


def _moved(to_state: str, minute: int | None) -> dict[str, Any]:
    at = {} if minute is None else {"at": (T0 + timedelta(minutes=minute)).isoformat()}
    return {"to_state": to_state, **at}


LINE: dict[str, Any] = {"dsl_version": "2"}


@pytest.mark.parametrize(
    ("state", "context", "minute"),
    [
        ("created", {}, 0),
        ("spec_review", {"transitions": [_moved("spec_review", 5)]}, 0),
        ("verifying", {"transitions": [_moved("executing", 5), _moved("verifying", 9)]}, 9),
        # Sent back to build: the time is of its second stay there.
        (
            "executing",
            {
                "transitions": [_moved(s, m) for m, s in ((5, "executing"), (6, "verifying"))]
                + [_moved("executing", 8)]
            },
            8,
        ),
        # A pause leaves it at the station it paused in.
        (
            "needs_human_input",
            {
                "transitions": [
                    _moved("executing", 5),
                    {**_moved("needs_human_input", 7), "from_state": "executing"},
                ]
            },
            5,
        ),
        ("executing", {}, None),  # it moved on, and no one recorded when
        ("executing", {"transitions": [_moved("executing", None)]}, None),
        ("triage", LINE, 0),
        ("fix", {**LINE, "transitions": [_moved("triage", 1), _moved("fix", 4)]}, 4),
    ],
)
def test_a_run_says_since_when_it_is_at_its_station(
    client: TestClient, workflow_db, state: str, context: dict[str, Any], minute: int | None
) -> None:
    _seed(workflow_db, current_state=state, context=context)
    (item,) = client.get("/workflow/runs").json()["items"]
    expected = None if minute is None else f"2026-12-01T09:{minute:02}:00Z"
    assert item["station_since"] == expected


@pytest.mark.parametrize(
    ("state", "status", "visit", "waiting"),
    [
        ("executing", "running", None, False),
        ("spec_review", "running", None, True),
        ("plan_review", "running", None, True),
        ("awaiting_review", "running", None, True),
        ("needs_human_input", "escalated", None, True),
        ("triage", "running", "running", False),
        ("sign_off", "running", "waiting", True),
        ("sign_off", "cancelled", "waiting", False),
        ("failed", "failed", None, False),
    ],
)
def test_a_run_says_when_it_waits_on_a_person(
    client: TestClient, workflow_db, state: str, status: str, visit: str | None, waiting: bool
) -> None:
    run_id = _seed(workflow_db, current_state=state, status=status)
    if visit is not None:
        with workflow_db.factory() as session:
            session.add(
                WorkflowStationVisit(
                    workspace_id=WS,
                    workflow_run_id=run_id,
                    definition_revision_id=uuid.uuid4(),
                    state=state,
                    visit=1,
                    kind="human",
                    status=visit,
                    started_at=T0,
                )
            )
            session.commit()
    (item,) = client.get("/workflow/runs").json()["items"]
    assert item["waiting_on_person"] is waiting


def test_another_workspaces_run_never_appears(client: TestClient, workflow_db) -> None:
    mine = str(_seed(workflow_db))
    _seed(workflow_db, workspace_id=OTHER_WS, targets=[{"repo": "acme/widgets"}])
    assert _ids(client) == [mine]
    assert _ids(client, repository="acme/widgets") == []
