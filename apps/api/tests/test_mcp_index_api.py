"""F20 API tests: MCP index control plane (PATCH / reindex / GET index).

Covers AC2 (auto-provision + enqueue on switch, idempotent), AC14 (switch-away
purge), AC16 (RBAC: admin to mutate, member to read), plus the reindex 409 guard.

Hermetic: in-memory SQLite (StaticPool), an in-memory MCP manager with the
fixture transport (no live traffic), and a patched ``enqueue_full_sync`` so no
Celery/Redis broker is needed.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers.mcp import get_mcp_manager, get_mcp_session_factory
from scf_api.services import mcp_index_service
from scf_contracts import Chunk, MCPAuth, UserRole
from scf_db.base import Base
from scf_db.models import (
    KnowledgeSource,
    MCPIndexedResource,
    RetrievalChunk,
    RetrievalTermStat,
    RetrievalWorkspaceStat,
    Workspace,
)
from scf_db.models.enums import KnowledgeSourceKind, SyncMode
from scf_knowledge import PgVectorStore
from scf_mcp import MCPConnectionManager
from scf_mcp.testing import sample_connection, sample_transport

WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")


@pytest.fixture
def session_factory() -> sessionmaker[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with factory() as session:
        session.add(Workspace(id=WORKSPACE_ID, name="Acme", slug="acme"))
        session.commit()
    return factory


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(mcp_index_service, "enqueue_full_sync", lambda sid: calls.append(str(sid)))
    return calls


@pytest.fixture
def app(
    session_factory: sessionmaker[Session],
    authenticate_app: Callable[..., FastAPI],
    enqueued: list[str],
) -> FastAPI:
    application = create_app()
    authenticate_app(application)  # admin in WORKSPACE_ID
    manager = MCPConnectionManager(transport_factory=lambda conn, _workspace: sample_transport())
    application.dependency_overrides[get_mcp_manager] = lambda: manager
    application.dependency_overrides[get_mcp_session_factory] = lambda: session_factory
    return application


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


def _principal(role: UserRole) -> Principal:
    return Principal(
        user_id=uuid.uuid4(),
        workspace_id=WORKSPACE_ID,
        role=role,
        email="x@scf.local",
        auth_method="test",
        scopes=["*"],
    )


def _register(client: TestClient) -> str:
    conn = sample_connection(freshness_sla_minutes=15)
    resp = client.post("/mcp/connections", json=conn.model_dump(mode="json"))
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def test_switch_to_index_provisions_source_and_enqueues(
    client: TestClient, session_factory: sessionmaker[Session], enqueued: list[str]
) -> None:
    slug = _register(client)
    resp = client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "sync_and_index"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["index_strategy"] == "sync_and_index"

    with session_factory() as session:
        sources = list(
            session.scalars(select(KnowledgeSource).where(KnowledgeSource.uri == f"mcp://{slug}"))
        )
    assert len(sources) == 1
    source = sources[0]
    assert source.kind is KnowledgeSourceKind.MCP
    assert source.sync_mode is SyncMode.SYNC_AND_INDEX
    assert source.config["mcp_connection_id"] == slug
    assert source.config["allowed_namespaces"] == ["engineering", "architecture"]
    assert source.freshness_sla_minutes == 15
    # What the worker needs to reach the server itself.
    assert source.config["connection"] == sample_connection().model_dump(
        mode="json", include={"transport", "endpoint", "auth"}
    )
    assert enqueued == [str(source.id)]

    # AC2: re-issuing the same PATCH is idempotent (no duplicate source).
    client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "sync_and_index"})
    with session_factory() as session:
        again = list(
            session.scalars(select(KnowledgeSource).where(KnowledgeSource.uri == f"mcp://{slug}"))
        )
    assert len(again) == 1


def test_switch_away_purges_index(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    slug = _register(client)
    client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "sync_and_index"})
    with session_factory() as session:
        source = session.scalar(
            select(KnowledgeSource).where(KnowledgeSource.uri == f"mcp://{slug}")
        )
        assert source is not None
        source_id = source.id
        source.chunk_count = source.file_count = 1
        session.add(
            RetrievalChunk(
                workspace_id=WORKSPACE_ID,
                knowledge_source_id=source_id,
                chunk_type="mcp_resource",
                weight=1.0,
                content="indexed",
                path=f"mcp://{slug}/confluence://engineering/p",
                content_hash="h1",
                # Every writer sets tsv (the PG BM25 leg queries it directly;
                # on this SQLite test backend the column degrades to TEXT,
                # holding the token-joined text the 'simple' vector is built
                # from).
                tsv="indexed",
            )
        )
        session.add(
            MCPIndexedResource(
                workspace_id=WORKSPACE_ID,
                knowledge_source_id=source_id,
                connection_slug=slug,
                resource_uri="confluence://engineering/p",
                content_hash="h1",
                chunk_count=1,
            )
        )
        session.commit()

    resp = client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "query_through"})
    assert resp.status_code == 200

    with session_factory() as session:
        chunks = list(
            session.scalars(
                select(RetrievalChunk).where(RetrievalChunk.knowledge_source_id == source_id)
            )
        )
        ledger = list(
            session.scalars(
                select(MCPIndexedResource).where(
                    MCPIndexedResource.knowledge_source_id == source_id
                )
            )
        )
        source = session.get(KnowledgeSource, source_id)
    assert chunks == []
    assert ledger == []
    assert source is not None and source.config["index_status"] == "disabled"
    assert (source.chunk_count, source.file_count) == (0, 0)  # the stored counts (#675)


def test_a_purge_leaves_the_keyword_statistics_as_they_were(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    """#797: as if the source's chunks had never been indexed."""
    slug = _register(client)
    client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "sync_and_index"})
    store = PgVectorStore(session_factory, None)
    with session_factory() as session:
        repo = KnowledgeSource(workspace_id=WORKSPACE_ID, kind="repo", name="api", uri="api")
        session.add(repo)
        session.commit()
        mcp_id = session.scalars(
            select(KnowledgeSource.id).where(KnowledgeSource.uri == f"mcp://{slug}")
        ).one()
        repo_id = repo.id

    def stats() -> tuple[int, int, dict[str, int]]:
        with session_factory() as session:
            total = session.scalars(select(RetrievalWorkspaceStat)).one()
            terms = session.execute(select(RetrievalTermStat.term, RetrievalTermStat.df))
            return total.chunk_count, total.total_tokens, dict(terms.all())

    def index(source_id: uuid.UUID, *contents: str) -> None:
        chunks = [
            Chunk(
                content=content,
                path=f"{i}.md",
            )
            for i, content in enumerate(contents)
        ]
        store.index(str(source_id), chunks)

    index(repo_id, "retry helper", "login form")
    before = stats()
    index(mcp_id, "retry policy", "deploy runbook", "deploy retry")
    assert stats() != before

    client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "query_through"})

    assert stats() == before


def test_get_index_status_reflects_source(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    slug = _register(client)
    # Before switch: no source -> query_through default status.
    before = client.get(f"/mcp/connections/{slug}/index")
    assert before.status_code == 200
    assert before.json()["source_id"] is None

    client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "sync_and_index"})
    after = client.get(f"/mcp/connections/{slug}/index")
    assert after.status_code == 200
    body = after.json()
    assert body["index_strategy"] == "sync_and_index"
    assert body["source_id"] is not None
    assert body["status"] == "pending"
    assert body["freshness_sla_minutes"] == 15
    assert body["stale"] is True  # never synced yet


@pytest.mark.parametrize(
    ("own_sla", "minutes_ago", "stale"),
    [(None, 10, False), (None, 31, True), (60, 31, False), (60, 61, True)],
)
def test_index_status_staleness_follows_the_shared_rule(
    client: TestClient,
    session_factory: sessionmaker[Session],
    own_sla: int | None,
    minutes_ago: int,
    stale: bool,
) -> None:
    from datetime import UTC, datetime, timedelta

    from scf_db.models import KnowledgeSource

    slug = _register(client)
    client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "sync_and_index"})
    source_id = client.get(f"/mcp/connections/{slug}/index").json()["source_id"]
    with session_factory() as session:
        source = session.get(KnowledgeSource, uuid.UUID(source_id))
        source.freshness_sla_minutes = own_sla
        source.last_synced_at = datetime.now(UTC) - timedelta(minutes=minutes_ago)
        session.commit()

    body = client.get(f"/mcp/connections/{slug}/index").json()

    assert body["stale"] is stale
    assert body["freshness_sla_minutes"] == (own_sla or 30)


def test_reindex_409_when_not_indexed(client: TestClient) -> None:
    slug = _register(client)  # default sample connection is sync_and_index? -> set query_through
    client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "query_through"})
    resp = client.post(f"/mcp/connections/{slug}/index/reindex")
    assert resp.status_code == 409


def test_reindex_enqueues_when_indexed(client: TestClient, enqueued: list[str]) -> None:
    slug = _register(client)
    client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "sync_and_index"})
    enqueued.clear()
    resp = client.post(f"/mcp/connections/{slug}/index/reindex")
    assert resp.status_code == 202
    assert len(enqueued) == 1


def test_patch_requires_admin_and_get_requires_member(app: FastAPI, client: TestClient) -> None:
    slug = _register(client)  # registered as admin

    # A member may not flip index_strategy (admin-only) -> 403.
    app.dependency_overrides[get_current_principal] = lambda: _principal(UserRole.MEMBER)
    denied = client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "sync_and_index"})
    assert denied.status_code == 403
    # ...but a member may read the index status (READ).
    allowed = client.get(f"/mcp/connections/{slug}/index")
    assert allowed.status_code == 200

    # A viewer (READ only) may not reindex (admin-only) -> 403.
    app.dependency_overrides[get_current_principal] = lambda: _principal(UserRole.VIEWER)
    assert client.post(f"/mcp/connections/{slug}/index/reindex").status_code == 403


def _config(session_factory: sessionmaker[Session], slug: str) -> dict[str, object]:
    with session_factory() as session:
        return session.scalars(
            select(KnowledgeSource.config).where(KnowledgeSource.uri == f"mcp://{slug}")
        ).one()


def test_the_source_follows_a_change_of_namespaces(
    client: TestClient, session_factory: sessionmaker[Session], enqueued: list[str]
) -> None:
    slug = _register(client)
    narrower = {"allowed_namespaces": ["architecture"]}
    assert client.patch(f"/mcp/connections/{slug}", json=narrower).status_code == 200
    assert enqueued == []  # not indexed, so there is no source to follow it
    client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "sync_and_index"})

    changed = client.patch(f"/mcp/connections/{slug}", json={"allowed_namespaces": ["engineering"]})
    assert changed.status_code == 200
    assert _config(session_factory, slug)["allowed_namespaces"] == ["engineering"]
    assert len(enqueued) == 2
    client.patch(f"/mcp/connections/{slug}", json={"name": "Another name"})
    assert len(enqueued) == 2

    # Registered once more, with other namespaces.
    _register(client)
    kept = _config(session_factory, slug)
    assert kept["allowed_namespaces"] == ["engineering", "architecture"]
    assert len(enqueued) == 3

    # A connection that is not indexed any more stays so, whatever else changes.
    client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "query_through"})
    client.patch(f"/mcp/connections/{slug}", json=narrower)
    _register(client)
    assert _config(session_factory, slug)["index_status"] == "disabled"
    assert len(enqueued) == 3


def test_only_an_admin_registers_other_settings_for_an_indexed_connection(
    app: FastAPI, client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    open_to_all = sample_connection().model_copy(update={"auth": MCPAuth()})
    body = open_to_all.model_dump(mode="json")
    assert client.post("/mcp/connections", json=body).status_code == 201
    slug = open_to_all.id
    client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "sync_and_index"})
    before = _config(session_factory, slug)

    app.dependency_overrides[get_current_principal] = lambda: _principal(UserRole.MEMBER)
    assert client.post("/mcp/connections", json=body).status_code == 201
    for other in ({"allowed_namespaces": []}, {"index_strategy": "query_through"}):
        assert client.post("/mcp/connections", json=body | other).status_code == 403
    assert _config(session_factory, slug) == before

    app.dependency_overrides[get_current_principal] = lambda: _principal(UserRole.ADMIN)
    off = body | {"index_strategy": "query_through"}
    assert client.post("/mcp/connections", json=off).status_code == 201
    assert _config(session_factory, slug)["index_status"] == "disabled"


def test_a_source_is_off_before_its_index_is_purged(
    client: TestClient, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    slug = _register(client)
    client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "sync_and_index"})
    seen: list[object] = []
    monkeypatch.setattr(
        PgVectorStore,
        "delete_chunks",
        lambda *_: seen.append(_config(session_factory, slug)["index_status"]),
    )
    client.patch(f"/mcp/connections/{slug}", json={"index_strategy": "query_through"})
    assert seen == ["disabled"]
