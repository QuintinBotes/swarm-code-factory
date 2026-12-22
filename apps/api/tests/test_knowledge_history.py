"""Searching the documents at a past date, over the API and the agent tools (#781)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal
from scf_api.main import create_app
from scf_api.mcp_server.knowledge_tools import KNOWLEDGE_TOOLS
from scf_api.routers.knowledge import get_knowledge_service
from scf_contracts import Chunk, UserRole
from scf_contracts.enums import ChunkType
from scf_db.models import (
    AuditLog,
    KnowledgeSource,
    RetrievalChunk,
    RetrievalChunkPast,
    User,
    Workspace,
)
from scf_knowledge import KnowledgeService

#: Mirrors ``conftest.py``'s test workspace.
WS = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
ADMIN = uuid.UUID("00000000-0000-0000-0000-0000000000a2")
MARCH, APRIL = datetime(2026, 3, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC)


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    """A plan that said spring from March on, and says summer since April."""
    sf: sessionmaker[Session] = sessionmaker(bind=db_engine, expire_on_commit=False)
    with sf() as session:
        session.add(Workspace(id=WS, name="Mine", slug="mine", settings={"other": 1}))
        session.flush()
        session.add(User(id=ADMIN, workspace_id=WS, email="admin@test.local"))
        source = KnowledgeSource(
            workspace_id=WS, kind="repo", name="docs", uri="docs", history_from=MARCH
        )
        session.add(source)
        session.commit()
    service = KnowledgeService.from_session_factory(sf, None, None)
    for when, season in ((MARCH, "spring"), (APRIL, "summer")):
        service.delete_source_paths(str(source.id), ["plan.md"])
        text = f"The launch is planned for {season}."
        chunk = Chunk(content=text, path="plan.md", chunk_type=ChunkType.MARKDOWN)
        service.index(str(source.id), [chunk])
        with sf() as session:
            for column in (RetrievalChunk.created_at, RetrievalChunkPast.gone_at):
                recent = column > datetime(2026, 12, 1, tzinfo=UTC)
                session.execute(update(column.class_).where(recent).values({column.key: when}))
            session.commit()
    return sf


def _client(
    factory: sessionmaker[Session],
    authenticate_app: Callable[..., FastAPI],
    role: UserRole = UserRole.ADMIN,
) -> TestClient:
    principal = Principal(user_id=ADMIN, workspace_id=WS, role=role)
    app = authenticate_app(create_app(), principal)

    def _db() -> Iterator[Session]:
        with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_knowledge_service] = lambda: KnowledgeService.from_session_factory(
        factory, None, None
    )
    return TestClient(app)


@pytest.fixture
def client(factory: sessionmaker[Session], authenticate_app: Any) -> TestClient:
    return _client(factory, authenticate_app)


def test_a_search_with_a_date_answers_from_that_date(client: TestClient) -> None:
    def search(**body: Any) -> dict[str, Any]:
        found = client.post("/knowledge/search", json={"query": "launch planned", **body})
        assert found.status_code == 200, found.text
        return found.json()

    now = search()
    assert [r["content"] for r in now["results"]] == ["The launch is planned for summer."]
    assert (now["at"], now["history_starts"]) == (None, [])

    past = search(at="2026-03-15T00:00:00Z")
    assert [r["content"] for r in past["results"]] == ["The launch is planned for spring."]
    assert (past["at"], past["history_starts"]) == ("2026-03-15T00:00:00Z", [])

    early = search(at="2026-02-01")
    assert early["results"] == []
    [start] = early["history_starts"]
    assert (start["name"], start["starts_at"]) == ("docs", "2026-03-01T00:00:00Z")
    assert client.post("/knowledge/search", json={"query": "x", "at": "soon"}).status_code == 422


def test_a_document_opens_as_it_was(client: TestClient) -> None:
    def read(**params: str) -> Any:
        return client.get("/knowledge/document", params={"source": "docs", **params})

    [then] = read(path="plan.md", at="2026-03-15T00:00:00Z").json()["passages"]
    assert then["content"] == "The launch is planned for spring."
    [now] = read(path="plan.md").json()["passages"]
    assert now["content"] == "The launch is planned for summer."
    early = read(path="plan.md", at="2026-02-01T00:00:00Z")
    assert early.status_code == 404
    assert "history for this source starts on 2026-03-01" in early.json()["detail"]
    assert read(path="other.md", at="2026-03-15T00:00:00Z").status_code == 404


@pytest.mark.parametrize("at", ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-12:00"])
def test_a_moment_that_is_out_of_range_is_refused(client: TestClient, at: str) -> None:
    for body in ({"at": at}, {"scope": {"at": at}}, {"scope": {"indexed_after": at}}):
        assert client.post("/knowledge/search", json={"query": "x", **body}).status_code == 422
    params = {"source": "docs", "path": "plan.md", "at": at}
    assert client.get("/knowledge/document", params=params).status_code == 422
    assert client.post("/context/assemble", json={"task": "x", "at": at}).status_code == 422


def test_the_agent_tools_take_a_date() -> None:
    for tool in KNOWLEDGE_TOOLS:
        assert "at" in tool.input_model.model_json_schema()["properties"], tool.name


def test_an_admin_sets_how_long_history_is_kept(
    client: TestClient, factory: sessionmaker[Session], authenticate_app: Any
) -> None:
    url = "/knowledge/settings/history"
    assert client.get(url).json() == {"days": 365}
    assert client.put(url, json={"days": 0}).status_code == 422
    assert client.put(url, json={"days": 90}).json() == {"days": 90}
    assert client.get(url).json() == {"days": 90}
    with factory() as session:
        assert session.get_one(Workspace, WS).settings["other"] == 1
        audit = session.scalars(select(AuditLog)).one()
        assert audit.action == "knowledge.history_settings_updated"
    member = _client(factory, authenticate_app, UserRole.MEMBER)
    assert member.get(url).status_code == 200
    assert member.put(url, json={"days": 30}).status_code == 403
