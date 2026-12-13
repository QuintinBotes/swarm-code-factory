"""Pausing, stopping and resuming the factory: the API, the CLI and what people see (#610)."""

from __future__ import annotations

import argparse
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_api import cli_factory
from scf_api.cli import build_parser
from scf_api.deps import Principal
from scf_api.main import create_app
from scf_api.routers.factory import get_wake_worker
from scf_api.routers.inbox import get_source_items
from scf_api.services import factory_pause
from scf_api.services.agent_dispatch import FactoryPaused, create_and_enqueue_run
from scf_api.services.slack_digest import build_digest, collect_snapshot
from scf_contracts import AgentObjective, UserRole
from scf_contracts.exception_reasons import ExceptionReason
from scf_db.models import (
    AgentRun,
    AuditLog,
    FactoryPause,
    RepositoryConnection,
    Task,
    WorkflowRun,
    Workspace,
)

# The tests dir is not an importable package: these mirror conftest.
WS = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
USER = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
OTHER = uuid.UUID("00000000-0000-0000-0000-0000000000f9")
ADMIN = Principal(
    user_id=USER,
    workspace_id=WS,
    role=UserRole.ADMIN,
    auth_method="test",
    scopes=["*"],
    decides=True,
)


@pytest.fixture(autouse=True)
def _no_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCF_AUTONOMY_DISABLED", raising=False)


@pytest.fixture
def woken() -> list[list[uuid.UUID]]:
    return []


@pytest.fixture
def make_client(
    authenticate_app: Callable[..., FastAPI], workflow_db: Any, woken: list[list[uuid.UUID]]
) -> Iterator[Callable[..., TestClient]]:
    def _make(principal: Principal = ADMIN) -> TestClient:
        app = workflow_db.install(create_app())
        authenticate_app(app, principal)
        app.dependency_overrides[get_wake_worker] = lambda: woken.append
        app.dependency_overrides[get_source_items] = (
            lambda: []
        )  # its other sources need more tables
        return TestClient(app)

    return _make


@pytest.fixture
def client(make_client: Callable[..., TestClient], workflow_db: Any) -> TestClient:
    _workspace(workflow_db, WS)
    return make_client()


def _workspace(workflow_db: Any, workspace_id: uuid.UUID) -> None:
    with workflow_db.factory() as s:
        s.add(Workspace(id=workspace_id, name="W", slug=f"ws-{workspace_id.hex[-4:]}"))
        s.commit()


def _status(make_client: Callable[..., TestClient], workspace_id: uuid.UUID) -> dict[str, Any]:
    client = make_client(ADMIN.model_copy(update={"workspace_id": workspace_id}))
    return client.get("/factory/status").json()


def _repository(
    workflow_db: Any, name: str = "acme/app", workspace_id: uuid.UUID = WS
) -> uuid.UUID:
    with workflow_db.factory() as s:
        row = RepositoryConnection(workspace_id=workspace_id, repo_id=name, name=name)
        s.add(row)
        s.commit()
        return row.id


def _task(workflow_db: Any, repo: str = "acme/app") -> uuid.UUID:
    task_id = workflow_db.seed_task(WS)
    with workflow_db.factory() as s:
        s.get(Task, task_id).repo_targets = [{"repo": repo}]
        s.commit()
    return task_id


def _audits(workflow_db: Any) -> list[tuple[str, str | None, uuid.UUID | None]]:
    with workflow_db.factory() as s:
        rows = s.scalars(select(AuditLog).where(AuditLog.action.like("factory.%"))).all()
        return [(r.action, r.reason, r.actor_id) for r in rows]


# --------------------------------------------------------------------------- #
# The routes                                                                   #
# --------------------------------------------------------------------------- #


def test_pausing_and_resuming_a_workspace(
    client: TestClient, workflow_db: Any, woken: list[list[uuid.UUID]]
) -> None:
    running = client.get("/factory/status").json()
    assert (running["paused"], running["kill_switch"], running["pauses"]) == (False, False, [])

    paused = client.post("/factory/pause", json={"reason": "bad release"})

    assert paused.status_code == 200, paused.text
    body = client.get("/factory/status").json()
    assert (body["paused"], body["kill_switch"]) == (True, False)
    [pause] = body["pauses"]
    assert (pause["scope"], pause["reason"], pause["paused_by"]) == (
        "workspace",
        "bad release",
        f"user:{USER}",
    )
    resumed = client.post("/factory/resume", json={"reason": "rolled back"})
    assert resumed.status_code == 200 and resumed.json()["paused"] is False
    assert client.post("/factory/resume", json={}).status_code == 404
    assert _audits(workflow_db) == [
        ("factory.paused", "bad release", USER),
        ("factory.resumed", "rolled back", USER),
    ]
    assert woken == [[], [WS]]
    with workflow_db.factory() as s:
        row = s.scalars(select(FactoryPause)).one()  # kept as history
        assert (row.resumed_by, row.resume_reason) == (f"user:{USER}", "rolled back")


def test_resuming_a_repository_leaves_the_workspace_paused(
    client: TestClient, workflow_db: Any
) -> None:
    repository = str(_repository(workflow_db))
    client.post("/factory/pause", json={"reason": "all"})
    client.post("/factory/pause", json={"reason": "one", "repository_id": repository})

    body = client.post("/factory/resume", json={"repository_id": repository}).json()

    assert body["paused"] is True
    assert [(p["scope"], p["covers"]) for p in body["pauses"]] == [("workspace", "this workspace")]


def test_another_workspaces_repository_is_not_found(client: TestClient, workflow_db: Any) -> None:
    _workspace(workflow_db, OTHER)
    theirs = str(_repository(workflow_db, workspace_id=OTHER))
    for route in ("/factory/pause", "/factory/resume"):
        answer = client.post(route, json={"reason": "x", "repository_id": theirs})
        assert answer.status_code == 404, answer.text


def test_the_api_stops_everything_only_when_the_workspace_is_alone(
    client: TestClient, workflow_db: Any
) -> None:
    stopped = client.post("/factory/pause", json={"reason": "stop", "everywhere": True})
    assert stopped.status_code == 200
    assert stopped.json()["kill_switch"] is True
    assert stopped.json()["pauses"][0]["scope"] == "every_workspace"
    assert client.post("/factory/resume", json={"everywhere": True}).json()["paused"] is False

    _workspace(workflow_db, OTHER)
    for route in ("/factory/pause", "/factory/resume"):
        answer = client.post(route, json={"reason": "x", "everywhere": True})
        assert answer.status_code == 403
    assert client.get("/factory/status").json()["paused"] is False


def test_one_scope_at_a_time(client: TestClient) -> None:
    body = {"reason": "x", "everywhere": True, "repository_id": str(uuid.uuid4())}
    assert client.post("/factory/pause", json=body).status_code == 422
    assert client.post("/factory/pause", json={"reason": ""}).status_code == 422


@pytest.mark.parametrize("role", [UserRole.VIEWER, UserRole.MEMBER])
def test_only_an_admin_pauses(
    make_client: Callable[..., TestClient], workflow_db: Any, role: UserRole
) -> None:
    _workspace(workflow_db, WS)
    client = make_client(ADMIN.model_copy(update={"role": role}))
    assert client.get("/factory/status").status_code == 200
    for route in ("/factory/pause", "/factory/resume"):
        assert client.post(route, json={"reason": "x"}).status_code == 403


def test_only_a_person_resumes(make_client: Callable[..., TestClient], workflow_db: Any) -> None:
    _workspace(workflow_db, WS)
    key = make_client(ADMIN.model_copy(update={"decides": False}))
    assert key.post("/factory/pause", json={"reason": "alert"}).status_code == 200
    assert key.post("/factory/resume", json={}).status_code == 403
    assert key.get("/factory/status").json()["paused"] is True


def test_the_environment_override_shows_in_the_status(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SCF_AUTONOMY_DISABLED", "1")
    body = client.get("/factory/status").json()
    assert (body["autonomy_disabled"], body["kill_switch"], body["paused"]) == (True, True, False)


# --------------------------------------------------------------------------- #
# Starting runs                                                                #
# --------------------------------------------------------------------------- #


def test_a_paused_repository_starts_no_workflow_run(client: TestClient, workflow_db: Any) -> None:
    repository = str(_repository(workflow_db))
    here, elsewhere = _task(workflow_db), _task(workflow_db, "acme/other")
    client.post("/factory/pause", json={"reason": "x", "repository_id": repository})

    refused = client.post("/workflow/runs", json={"task_id": str(here)})

    assert (refused.status_code, refused.json()["detail"]) == (409, "factory_paused")
    started = client.post("/workflow/runs", json={"task_id": str(elsewhere)})
    assert started.status_code < 300, started.text
    client.post("/factory/resume", json={"repository_id": repository})
    assert client.post("/workflow/runs", json={"task_id": str(here)}).status_code < 300


def test_a_paused_workspace_starts_no_agent_run(agent_session: Session) -> None:
    actor = factory_pause.Actor("user:a")
    factory_pause.pause(agent_session, workspace_id=WS, actor=actor, reason="x")

    with pytest.raises(FactoryPaused, match="factory_paused"):
        create_and_enqueue_run(
            objective=AgentObjective(objective="Summarise the incidents"),
            workspace_id=WS,
            session=agent_session,
            enqueue=lambda _objective: None,
        )
    assert agent_session.scalars(select(AgentRun)).all() == []


def test_cancelling_in_flight_work_cancels_the_runs_the_pause_covers(
    client: TestClient, workflow_db: Any
) -> None:
    repository = str(_repository(workflow_db))
    runs = [
        client.post("/workflow/runs", json={"task_id": str(_task(workflow_db, repo))}).json()["id"]
        for repo in ("acme/app", "acme/other")
    ]

    body = client.post(
        "/factory/pause",
        json={"reason": "x", "repository_id": repository, "cancel_in_flight": True},
    ).json()

    assert (body["cancelled_runs"], body["cancel_failed_runs"]) == ([runs[0]], [])
    with workflow_db.factory() as s:
        states = {
            str(r.id): r.status.value for r in s.scalars(select(WorkflowRun)) if r.id is not None
        }
    assert states[runs[0]] == "cancelled" and states[runs[1]] != "cancelled"


# --------------------------------------------------------------------------- #
# What people see                                                              #
# --------------------------------------------------------------------------- #


def test_the_inbox_shows_a_pause_and_its_end(client: TestClient) -> None:
    client.post("/factory/pause", json={"reason": "bad release"})
    [item] = client.get("/inbox").json()["items"]
    assert (item["kind"], item["reason"]) == ("factory_paused", "bad release")
    assert item["title"] == "The factory is paused for this workspace"

    client.post("/factory/resume", json={"reason": "rolled back"})
    [item] = client.get("/inbox").json()["items"]
    assert (item["kind"], item["reason"]) == ("factory_resumed", "rolled back")


def test_a_pause_and_its_end_wait_on_a_person_and_never_page(client: TestClient) -> None:
    client.post("/factory/pause", json={"reason": "bad release"})
    [paused] = client.get("/inbox").json()["items"]
    client.post("/factory/resume", json={"reason": "rolled back"})
    [resumed] = client.get("/inbox").json()["items"]

    for item in (paused, resumed):
        assert item["exception"] == ExceptionReason.FACTORY_PAUSED
    assert not ExceptionReason.FACTORY_PAUSED.pages


def test_the_digest_shows_a_pause_and_its_end(client: TestClient, workflow_db: Any) -> None:
    client.post("/factory/pause", json={"reason": "bad release"})
    client.post("/factory/resume", json={"reason": "rolled back"})

    text = build_digest(
        collect_snapshot(workflow_db.factory, workspace_id=WS, until=datetime.now(UTC))
    )

    assert "*Factory pauses*" in text
    assert f"paused for this workspace: bad release (user:{USER})" in text
    assert f"resumed by user:{USER}: rolled back" in text


# --------------------------------------------------------------------------- #
# The CLI                                                                      #
# --------------------------------------------------------------------------- #


def _cli(
    workflow_db: Any, monkeypatch: pytest.MonkeyPatch, *argv: str
) -> tuple[int, list[list[uuid.UUID]]]:
    woken: list[list[uuid.UUID]] = []
    monkeypatch.setattr(factory_pause, "wake_worker", woken.append)
    args: argparse.Namespace = build_parser().parse_args(["factory", *argv])
    with workflow_db.factory() as s:
        return cli_factory.apply(args, s), woken


def test_the_cli_stops_every_workspace_and_lifts_the_stop(
    workflow_db: Any,
    client: TestClient,
    make_client: Callable[..., TestClient],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _workspace(workflow_db, OTHER)
    code, _ = _cli(workflow_db, monkeypatch, "pause", "--everywhere", "--reason", "stop")
    assert code == 0
    for workspace_id in (WS, OTHER):
        body = _status(make_client, workspace_id)
        assert body["kill_switch"] is True
    # Each workspace's own audit log says so.
    with workflow_db.factory() as s:
        rows = s.scalars(select(AuditLog).where(AuditLog.action == "factory.stopped")).all()
        assert {r.workspace_id for r in rows} == {WS, OTHER}
        assert all(r.actor_label.startswith("cli:") for r in rows)

    assert _cli(workflow_db, monkeypatch, "status", "--workspace", "ws-00a1")[0] == 0
    assert "paused: every workspace" in capsys.readouterr().out
    assert _cli(workflow_db, monkeypatch, "resume", "--everywhere")[0] == 0
    assert client.get("/factory/status").json()["paused"] is False


def test_the_cli_pauses_one_repository(
    workflow_db: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _repository(workflow_db)
    scope = ("--workspace", "ws-00a1", "--repository", "ACME/app")
    assert _cli(workflow_db, monkeypatch, "pause", *scope, "--reason", "x")[0] == 0
    [pause] = client.get("/factory/status").json()["pauses"]
    assert (pause["repository_id"], pause["covers"]) == (str(repository), "acme/app")

    code, woken = _cli(workflow_db, monkeypatch, "resume", *scope)
    assert (code, woken) == (0, [[WS]])
    with pytest.raises(LookupError, match="not paused"):
        _cli(workflow_db, monkeypatch, "resume", *scope)
    with pytest.raises(LookupError, match="no repository"):
        _cli(
            workflow_db,
            monkeypatch,
            *("pause", "--workspace", "ws-00a1", "--repository", "acme/none", "--reason", "x"),
        )
    with pytest.raises(LookupError, match="no workspace"):
        _cli(workflow_db, monkeypatch, "pause", "--workspace", "none", "--reason", "x")
    with pytest.raises(LookupError, match="needs --workspace"):
        _cli(
            workflow_db,
            monkeypatch,
            *("pause", "--everywhere", "--repository", "acme/app", "--reason", "x"),
        )
