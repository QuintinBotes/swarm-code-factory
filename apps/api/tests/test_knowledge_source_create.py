"""``POST /knowledge/sources``: a repository knowledge source made over the API (#532)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.deps import Principal
from scf_api.main import create_app
from scf_api.routers.knowledge import get_knowledge_session_factory
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import KnowledgeSource, RepositoryConnection, Workspace
from scf_db.session import create_session_factory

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
) -> TestClient:
    app = authenticate_app(create_app(), principal)
    app.dependency_overrides[get_knowledge_session_factory] = lambda: factory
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
