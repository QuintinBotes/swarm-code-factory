"""Board routes through the API (#373): store, change, map and dry-run resolve.

Role and cross-workspace refusal for every route also run in the enforcement matrix
(``tests/security``); this file covers what the routes store, refuse and answer.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine, func, select
from sqlalchemy.orm import Session

from scf_api.auth.service import AuthService, get_auth_service
from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers.agent import get_tracker_adapter_factory
from scf_contracts import UserRole
from scf_contracts.audit import AuditEvent
from scf_contracts.pm import ExternalTask, RoutingFacts
from scf_contracts.pm import PMProvider as ContractsProvider
from scf_db.base import Base
from scf_db.models import Project, RepositoryConnection, Workspace
from scf_db.models.enums import PMProvider
from scf_db.models.pm import PMConnection
from scf_db.models.routing import BoardRoute
from scf_integrations.pm.errors import ExternalNotFound

WS = uuid.UUID("00000000-0000-0000-0000-0000000373a1")
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-0000000373b2")
ROUTES = "/integration/routes"


class Sink:
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def emit(self, event: AuditEvent) -> None:
        self.events.append(event)


class Tracker:
    """A GitHub Issues adapter whose item ``acme/api#7`` carries ``labels``."""

    def __init__(self) -> None:
        self.labels = ["backend"]
        self.fetched: list[str] = []

    async def fetch_external(self, external_id: str) -> ExternalTask:
        self.fetched.append(external_id)
        if external_id != "7":
            raise ExternalNotFound(external_id)
        return ExternalTask(
            provider=ContractsProvider.github_issues,
            external_id="7",
            external_key="acme/api#7",
            url="https://github.com/acme/api/issues/7",
            title="Fix it in acme/web",
            description_md="Use the repository acme/web.",
            status_name="open",
            labels=self.labels,
            external_updated_at=datetime(2026, 12, 1, tzinfo=UTC),
            routing=RoutingFacts(labels=self.labels),
        )


@pytest.fixture
def sink() -> Sink:
    return Sink()


@pytest.fixture
def tracker() -> Tracker:
    return Tracker()


@pytest.fixture
def ids() -> dict[str, uuid.UUID]:
    return {k: uuid.uuid4() for k in ("project", "board", "api", "web", "off", "foreign", "fp")}


@pytest.fixture
def session(ids: dict[str, uuid.UUID]) -> Iterator[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:
        s.add_all(
            [
                Workspace(id=WS, name="Routes", slug="routes-373"),
                Workspace(id=OTHER_WS, name="Other", slug="other-373"),
            ]
        )
        s.flush()
        s.add_all(
            [
                Project(id=ids["project"], workspace_id=WS, name="Apollo", key="APO"),
                Project(id=ids["fp"], workspace_id=OTHER_WS, name="Theirs", key="THR"),
            ]
        )
        s.flush()
        s.add_all(
            [
                PMConnection(
                    id=ids["board"],
                    workspace_id=WS,
                    project_id=ids["project"],
                    provider=PMProvider.GITHUB_ISSUES,
                    name="api issues",
                    external_project_key="acme/api",
                    external_project_id="acme/api",
                ),
                repo(ids["api"], WS, "acme/api"),
                repo(ids["web"], WS, "acme/web"),
                repo(ids["off"], WS, "acme/old", active=False),
                repo(ids["foreign"], OTHER_WS, "acme/api"),
            ]
        )
        s.commit()
        yield s
    engine.dispose()


def repo(id_: uuid.UUID, ws: uuid.UUID, path: str, *, active: bool = True) -> Any:
    return RepositoryConnection(id=id_, workspace_id=ws, repo_id=path, name=path, is_active=active)


@pytest.fixture
def app(session: Session, sink: Sink, tracker: Tracker) -> FastAPI:
    app = create_app()
    app.dependency_overrides[get_auth_service] = lambda: AuthService(
        secret_key=b"r" * 32, audit_sink=sink
    )
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_tracker_adapter_factory] = lambda: lambda _conn: tracker
    act_as(app, UserRole.ADMIN)
    return app


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


def act_as(app: FastAPI, role: UserRole, workspace_id: uuid.UUID = WS) -> None:
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=uuid.uuid4(), workspace_id=workspace_id, role=role, auth_method="test"
    )


def body(board: uuid.UUID, *targets: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"pm_connection_id": str(board), "priority": 0, "targets": list(targets), **extra}


def to(repo_id: uuid.UUID, role: str = "primary", **extra: Any) -> dict[str, Any]:
    return {"repository_connection_id": str(repo_id), "role": role, **extra}


def test_admin_creates_a_route_with_targets_roles_and_base_branch(
    client: TestClient, ids: dict[str, uuid.UUID], sink: Sink, session: Session
) -> None:
    resp = client.post(
        ROUTES,
        json=body(
            ids["board"],
            to(ids["api"], base_branch="release"),
            to(ids["web"], "secondary"),
            match={"labels": ["backend"]},
            priority=5,
        ),
    )
    assert resp.status_code == 201, resp.text
    out = resp.json()
    assert (out["pm_connection_id"], out["project_id"], out["priority"]) == (
        str(ids["board"]),
        None,
        5,
    )
    assert [(t["repository"], t["role"], t["base_branch"]) for t in out["targets"]] == [
        ("github.com/acme/api", "primary", "release"),
        ("github.com/acme/web", "secondary", None),
    ]
    assert session.get(BoardRoute, uuid.UUID(out["id"])) is not None
    assert [e.action for e in sink.events] == ["board_route.created"]


def test_a_native_project_is_a_board_too(client: TestClient, ids: dict[str, uuid.UUID]) -> None:
    resp = client.post(
        ROUTES, json={"project_id": str(ids["project"]), "priority": 0, "targets": [to(ids["api"])]}
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["project_id"] == str(ids["project"])


@pytest.mark.parametrize(
    "extra",
    [
        {"pm_connection_id": None},
        {"project_id": "PROJECT"},
    ],
    ids=["no-board", "two-boards"],
)
def test_a_route_belongs_to_exactly_one_board(
    client: TestClient, ids: dict[str, uuid.UUID], extra: dict[str, Any]
) -> None:
    extra = {k: str(ids["project"]) if v == "PROJECT" else v for k, v in extra.items()}
    assert (
        client.post(ROUTES, json={**body(ids["board"], to(ids["api"])), **extra}).status_code == 422
    )


def test_several_targets_need_exactly_one_primary(
    client: TestClient, ids: dict[str, uuid.UUID]
) -> None:
    resp = client.post(ROUTES, json=body(ids["board"], to(ids["api"]), to(ids["web"])))
    assert resp.status_code == 422
    assert "exactly one primary" in resp.text


@pytest.mark.parametrize(
    "match",
    [{"title": "x"}, {"labels": ["a"], "regex": ".*"}, {"project_field": {"field": "a"}}],
)
def test_an_unknown_match_key_is_422(
    client: TestClient, ids: dict[str, uuid.UUID], match: dict[str, Any]
) -> None:
    assert (
        client.post(ROUTES, json=body(ids["board"], to(ids["api"]), match=match)).status_code == 422
    )


@pytest.mark.parametrize("which", ["foreign", "off", "missing"])
def test_a_target_must_be_an_active_repository_of_the_workspace(
    client: TestClient, ids: dict[str, uuid.UUID], which: str, session: Session
) -> None:
    target = ids.get(which, uuid.uuid4())
    resp = client.post(ROUTES, json=body(ids["board"], to(ids["api"]), to(target, "secondary")))
    assert resp.status_code == 422
    assert "not an active repository of this workspace" in resp.json()["detail"]
    assert session.scalar(select(func.count()).select_from(BoardRoute)) == 0


def test_a_change_to_a_foreign_or_inactive_target_is_422(
    client: TestClient, ids: dict[str, uuid.UUID]
) -> None:
    route = client.post(ROUTES, json=body(ids["board"], to(ids["api"]))).json()
    resp = client.patch(f"{ROUTES}/{route['id']}", json={"targets": [to(ids["foreign"])]})
    assert resp.status_code == 422


def test_another_workspaces_board_is_404(client: TestClient, ids: dict[str, uuid.UUID]) -> None:
    resp = client.post(
        ROUTES, json={"project_id": str(ids["fp"]), "priority": 0, "targets": [to(ids["api"])]}
    )
    assert resp.status_code == 404


def test_admin_changes_reorders_and_deletes_and_each_change_is_audited(
    client: TestClient, ids: dict[str, uuid.UUID], sink: Sink
) -> None:
    first = client.post(ROUTES, json=body(ids["board"], to(ids["api"]), priority=1)).json()
    second = client.post(
        ROUTES, json=body(ids["board"], to(ids["web"]), priority=2, match={"labels": ["web"]})
    ).json()

    changed = client.patch(f"{ROUTES}/{first['id']}", json={"match": {"labels": ["api"]}})
    assert changed.status_code == 200 and changed.json()["match"]["labels"] == ["api"]
    reordered = client.patch(f"{ROUTES}/{second['id']}", json={"priority": 0})
    assert reordered.status_code == 200
    board = next(
        b for b in client.get(f"{ROUTES}/map").json() if b["board_id"] == str(ids["board"])
    )
    assert [r["id"] for r in board["routes"]] == [second["id"], first["id"]]

    assert client.delete(f"{ROUTES}/{first['id']}").status_code == 204
    assert client.patch(f"{ROUTES}/{first['id']}", json={"priority": 3}).status_code == 404
    assert [e.action for e in sink.events] == [
        "board_route.created",
        "board_route.created",
        "board_route.updated",
        "board_route.updated",
        "board_route.deleted",
    ]
    assert sink.events[3].details == {"priority": 0}


@pytest.mark.parametrize("role", [UserRole.MEMBER, UserRole.VIEWER])
def test_members_read_the_map_but_cannot_change_routes(
    app: FastAPI, client: TestClient, ids: dict[str, uuid.UUID], role: UserRole
) -> None:
    route = client.post(ROUTES, json=body(ids["board"], to(ids["api"]))).json()
    act_as(app, role)
    assert client.get(f"{ROUTES}/map").status_code == 200
    assert client.post(ROUTES, json=body(ids["board"], to(ids["api"]))).status_code == 403
    assert client.patch(f"{ROUTES}/{route['id']}", json={"priority": 1}).status_code == 403
    assert client.delete(f"{ROUTES}/{route['id']}").status_code == 403


def test_the_map_lists_every_board_with_provider_project_ordered_routes_and_paths(
    client: TestClient, ids: dict[str, uuid.UUID]
) -> None:
    default = client.post(ROUTES, json=body(ids["board"], to(ids["api"]), priority=100)).json()
    web = client.post(
        ROUTES, json=body(ids["board"], to(ids["web"]), priority=1, match={"labels": ["web"]})
    ).json()
    resp = client.get(f"{ROUTES}/map")
    assert resp.status_code == 200
    boards = {b["board_id"]: b for b in resp.json()}
    assert set(boards) == {str(ids["board"]), str(ids["project"])}  # not the other workspace's
    tracker = boards[str(ids["board"])]
    assert (tracker["kind"], tracker["provider"], tracker["external_project"]) == (
        "tracker",
        "github_issues",
        "acme/api",
    )
    assert [r["id"] for r in tracker["routes"]] == [web["id"], default["id"]]
    assert [[t["repository"] for t in r["targets"]] for r in tracker["routes"]] == [
        ["github.com/acme/web"],
        ["github.com/acme/api"],
    ]
    project = boards[str(ids["project"])]
    assert (
        project["kind"],
        project["provider"],
        project["external_project"],
        project["routes"],
    ) == (
        "project",
        "scf",
        "APO",
        [],
    )


def test_resolve_refetches_the_item_and_returns_the_decision_without_writing(
    client: TestClient, ids: dict[str, uuid.UUID], tracker: Tracker, session: Session, sink: Sink
) -> None:
    default = client.post(ROUTES, json=body(ids["board"], to(ids["api"]), priority=100)).json()
    web = client.post(
        ROUTES, json=body(ids["board"], to(ids["web"]), priority=1, match={"labels": ["web"]})
    ).json()
    before = (session.scalar(select(func.count()).select_from(BoardRoute)), len(sink.events))

    resp = client.post(f"{ROUTES}/resolve", json={"tracker_ref": "github_issues:acme/api#7"})
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert tracker.fetched == ["7"]
    assert out["pm_connection_id"] == str(ids["board"])
    assert (out["decision"]["outcome"], out["decision"]["route_id"]) == ("routed", default["id"])
    assert out["route"]["targets"][0]["repository"] == "github.com/acme/api"

    tracker.labels = ["web"]  # a fresh fetch, not a cached item
    out = client.post(f"{ROUTES}/resolve", json={"tracker_ref": "github_issues:acme/api#7"}).json()
    assert out["decision"]["route_id"] == web["id"]
    assert (
        session.scalar(select(func.count()).select_from(BoardRoute)),
        len(sink.events),
    ) == before


def test_resolve_reports_unroutable_and_ambiguous(
    client: TestClient, ids: dict[str, uuid.UUID]
) -> None:
    ref = {"tracker_ref": "github_issues:acme/api#7"}
    out = client.post(f"{ROUTES}/resolve", json=ref).json()
    assert (out["decision"]["outcome"], out["route"]) == ("unroutable", None)
    a = client.post(ROUTES, json=body(ids["board"], to(ids["api"]))).json()
    b = client.post(ROUTES, json=body(ids["board"], to(ids["web"]))).json()
    out = client.post(f"{ROUTES}/resolve", json=ref).json()
    assert out["decision"]["outcome"] == "ambiguous"
    assert set(out["decision"]["route_ids"]) == {a["id"], b["id"]}


@pytest.mark.parametrize("ref", ["github_issues:acme/api#8", "github_issues:acme/other#7", "nope"])
def test_resolve_an_unknown_item_is_404(client: TestClient, ref: str) -> None:
    assert client.post(f"{ROUTES}/resolve", json={"tracker_ref": ref}).status_code == 404
