"""``POST /knowledge/sources``: a repository knowledge source made over the API (#532)."""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.deps import Principal
from scf_api.main import create_app
from scf_api.routers import knowledge as knowledge_router
from scf_api.routers.knowledge import get_knowledge_service, get_knowledge_session_factory
from scf_api.settings import get_settings
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import KnowledgeSource, RepositoryConnection, Workspace
from scf_db.session import create_session_factory
from scf_knowledge import DeterministicEmbeddingClient, FixtureRerankerClient, KnowledgeService

#: Mirrors ``conftest.py``'s test workspace.
WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
OTHER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")


@pytest.fixture
def factory() -> sessionmaker[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)
    with sf() as session:
        session.add(Workspace(id=WORKSPACE_ID, name="Mine", slug="mine"))
        session.add(Workspace(id=OTHER_ID, name="Other", slug="other"))
        session.commit()
    return sf


def _connection(
    factory: sessionmaker[Session], workspace_id: uuid.UUID, *, active: bool = True
) -> uuid.UUID:
    with factory() as session:
        row = RepositoryConnection(
            workspace_id=workspace_id,
            repo_id=str(uuid.uuid4()),
            name=f"example-org/repo-{uuid.uuid4().hex[:6]}",
            host="git.example.test",
            is_active=active,
        )
        session.add(row)
        session.commit()
        return row.id


def _client(
    factory: sessionmaker[Session],
    authenticate_app: Callable[..., FastAPI],
    principal: Principal | None = None,
    sync_root: Path | None = None,
) -> TestClient:
    app = authenticate_app(create_app(), principal)
    app.dependency_overrides[get_knowledge_session_factory] = lambda: factory
    service = KnowledgeService.from_session_factory(
        factory, DeterministicEmbeddingClient(dimension=256), FixtureRerankerClient()
    )
    app.dependency_overrides[get_knowledge_service] = lambda: service
    if sync_root is not None:
        settings = get_settings().model_copy(update={"knowledge_sync_root": str(sync_root)})
        app.dependency_overrides[get_settings] = lambda: settings
    return TestClient(app)


@pytest.fixture
def client(
    factory: sessionmaker[Session], authenticate_app: Callable[..., FastAPI]
) -> Iterator[TestClient]:
    with _client(factory, authenticate_app) as c:
        yield c


def test_creates_a_repo_source_bound_to_the_connection(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    connection = _connection(factory, WORKSPACE_ID)
    resp = client.post(
        "/knowledge/sources",
        json={"repository_connection_id": str(connection), "freshness_sla_minutes": 60},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    with factory() as session:
        row = session.get(KnowledgeSource, uuid.UUID(body["id"]))
        repo = session.get(RepositoryConnection, connection)
        assert row is not None and repo is not None
        assert row.workspace_id == WORKSPACE_ID
        assert row.repository_connection_id == connection
        assert row.kind.value == "repo"
        assert row.uri == f"git.example.test/{repo.name}"
        assert body["name"] == repo.name
    assert body["kind"] == "repo"
    assert body["freshness_sla_minutes"] == 60
    assert body["chunk_count"] == 0
    # Listed by GET /knowledge/sources, under the name knowledge_document takes.
    assert [s["id"] for s in client.get("/knowledge/sources").json()] == [body["id"]]


def test_name_overrides_the_connection_name_and_a_second_source_conflicts(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    connection = str(_connection(factory, WORKSPACE_ID))
    made = client.post(
        "/knowledge/sources", json={"repository_connection_id": connection, "name": "backend"}
    )
    assert made.status_code == 201, made.text
    assert made.json()["name"] == "backend"
    again = client.post("/knowledge/sources", json={"repository_connection_id": connection})
    assert again.status_code == 409


@pytest.mark.parametrize("which", ["other workspace", "inactive", "missing"])
def test_a_foreign_inactive_or_missing_connection_is_not_found(
    client: TestClient, factory: sessionmaker[Session], which: str
) -> None:
    connection = {
        "other workspace": lambda: _connection(factory, OTHER_ID),
        "inactive": lambda: _connection(factory, WORKSPACE_ID, active=False),
        "missing": uuid.uuid4,
    }[which]()
    resp = client.post("/knowledge/sources", json={"repository_connection_id": str(connection)})
    assert resp.status_code == 404
    with factory() as session:
        assert session.scalars(select(KnowledgeSource)).all() == []


def test_a_viewer_cannot_create_a_source(
    factory: sessionmaker[Session], authenticate_app: Callable[..., FastAPI]
) -> None:
    viewer = Principal(
        user_id=uuid.uuid4(),
        workspace_id=WORKSPACE_ID,
        role=UserRole.VIEWER,
        auth_method="test",
        scopes=["read"],
    )
    connection = _connection(factory, WORKSPACE_ID)
    with _client(factory, authenticate_app, viewer) as c:
        resp = c.post("/knowledge/sources", json={"repository_connection_id": str(connection)})
    assert resp.status_code == 403


# --------------------------------------------------------------------------- #
# A local checkout source: a root in the workspace's sync directory (#592)     #
# --------------------------------------------------------------------------- #


@pytest.fixture
def sync_root(tmp_path: Path) -> Path:
    """FORGE_KNOWLEDGE_SYNC_ROOT with both workspaces' directories and a checkout in mine."""
    for workspace in (WORKSPACE_ID, OTHER_ID):
        (tmp_path / "sync" / str(workspace)).mkdir(parents=True)
    checkout = tmp_path / "sync" / str(WORKSPACE_ID) / "example-app"
    checkout.mkdir()
    (checkout / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    return tmp_path / "sync"


@pytest.fixture
def local(
    factory: sessionmaker[Session], authenticate_app: Callable[..., FastAPI], sync_root: Path
) -> Iterator[TestClient]:
    with _client(factory, authenticate_app, sync_root=sync_root) as c:
        yield c


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    jobs: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        knowledge_router, "enqueue_source_sync", lambda sid, **kw: jobs.append((sid, kw))
    )
    return jobs


def _sources(factory: sessionmaker[Session]) -> list[KnowledgeSource]:
    with factory() as session:
        return list(session.scalars(select(KnowledgeSource)).all())


def test_a_root_makes_a_source_without_a_connection_that_syncs_by_id(
    local: TestClient,
    factory: sessionmaker[Session],
    sync_root: Path,
    enqueued: list[tuple[str, dict[str, Any]]],
) -> None:
    resp = local.post("/knowledge/sources", json={"root": "example-app"})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert (body["kind"], body["name"], body["uri"], body["syncable"]) == (
        "repo",
        "example-app",
        "example-app",
        True,
    )
    (row,) = _sources(factory)
    assert row.workspace_id == WORKSPACE_ID
    assert row.repository_connection_id is None
    assert row.config == {"root": "example-app"}
    assert [s["id"] for s in local.get("/knowledge/sources").json()] == [body["id"]]

    sync = local.post("/knowledge/sync", json={"source_id": body["id"]})
    assert sync.status_code == 202, sync.text
    # The worker gets the stored root as this request resolved it.
    checkout = sync_root / str(WORKSPACE_ID) / "example-app"
    assert [job["root"] for _, job in enqueued] == [os.path.realpath(checkout)]

    # The same checkout spelled another way is the same source.
    again = local.post("/knowledge/sources", json={"root": f"{checkout}/./", "name": "x"})
    assert again.status_code == 409, again.text


def test_a_root_outside_the_workspace_sync_directory_is_refused(
    local: TestClient, factory: sessionmaker[Session], sync_root: Path
) -> None:
    mine = sync_root / str(WORKSPACE_ID)
    other = sync_root / str(OTHER_ID)
    sibling = sync_root / f"{WORKSPACE_ID}0"  # shares my directory's prefix
    sibling.mkdir()
    (mine / "escape").symlink_to(other, target_is_directory=True)
    for root in ("/etc", "..", f"../{OTHER_ID}", str(other), "escape", str(sibling)):
        resp = local.post("/knowledge/sources", json={"root": root})
        assert resp.status_code == 403, (root, resp.text)
    (mine / "file.txt").write_text("not a directory\n", encoding="utf-8")
    for root in ("does-not-exist", "file.txt", "a\u0000b"):
        resp = local.post("/knowledge/sources", json={"root": root})
        assert resp.status_code == 422, (root, resp.text)
    assert _sources(factory) == []


def test_a_root_is_refused_when_no_sync_directory_is_configured(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    resp = client.post("/knowledge/sources", json={"root": "example-app"})
    assert resp.status_code == 403, resp.text
    assert _sources(factory) == []


@pytest.mark.parametrize(
    "body", [{}, {"repository_connection_id": str(uuid.uuid4()), "root": "example-app"}]
)
def test_a_source_names_exactly_one_of_a_connection_or_a_root(
    local: TestClient, body: dict[str, str]
) -> None:
    assert local.post("/knowledge/sources", json=body).status_code == 422


def test_a_stored_root_swapped_for_a_link_out_is_refused_at_sync(
    local: TestClient, sync_root: Path, enqueued: list[tuple[str, dict[str, Any]]]
) -> None:
    source_id = local.post("/knowledge/sources", json={"root": "example-app"}).json()["id"]
    checkout = sync_root / str(WORKSPACE_ID) / "example-app"
    checkout.rename(checkout.with_name("moved"))
    checkout.symlink_to(sync_root / str(OTHER_ID), target_is_directory=True)
    resp = local.post("/knowledge/sync", json={"source_id": source_id})
    assert resp.status_code == 403, resp.text
    assert enqueued == []


def test_another_workspace_cannot_create_read_or_sync_a_local_source(
    local: TestClient,
    factory: sessionmaker[Session],
    authenticate_app: Callable[..., FastAPI],
    sync_root: Path,
    enqueued: list[tuple[str, dict[str, Any]]],
) -> None:
    source_id = local.post("/knowledge/sources", json={"root": "example-app"}).json()["id"]
    outsider = Principal(
        user_id=uuid.uuid4(),
        workspace_id=OTHER_ID,
        role=UserRole.ADMIN,
        auth_method="test",
        scopes=["read", "write"],
    )
    with _client(factory, authenticate_app, outsider, sync_root) as other:
        assert other.get("/knowledge/sources").json() == []
        assert other.get(f"/knowledge/sources/{source_id}/sync").status_code == 404
        assert other.post("/knowledge/sync", json={"source_id": source_id}).status_code == 404
        # A root resolves in the outsider's own directory, so my checkout is out of reach.
        missing = other.post("/knowledge/sources", json={"root": "example-app"})
        assert missing.status_code == 422, missing.text
        escape = other.post("/knowledge/sources", json={"root": f"../{WORKSPACE_ID}/example-app"})
        assert escape.status_code == 403, escape.text
    assert enqueued == []
    assert len(_sources(factory)) == 1
