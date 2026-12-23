"""Integration tests for the F20 worker MCP sync tasks (Postgres-backed).

Exercises the real pipeline end-to-end: the F09 gateway adapter
(``GatewayMcpResourceFetcher`` over ``MCPGatewayClient`` + ``FakeTransport`` — no
live MCP traffic) -> ``McpSyncIndexer`` -> pgvector ``retrieval_chunk`` store +
the ``mcp_indexed_resource`` ledger + ``knowledge_sync_run`` rows.

Covers AC3 (persist chunks/ledger/run), AC4 (namespace scoping), AC6 (incremental
no-op by hash), AC8 (tombstone), AC9 (index-served retrieval, zero live calls),
AC10 (provenance), AC11 (redaction at rest), AC17 (read-only).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services import mcp_transport
from scf_api.settings import Settings
from scf_contracts import MCPResource
from scf_contracts.dtos import KnowledgeScope
from scf_db.base import Base
from scf_db.models import (
    KnowledgeSource,
    KnowledgeSyncRun,
    MCPIndexedResource,
    RetrievalChunk,
    Workspace,
)
from scf_db.models.enums import KnowledgeSourceKind, RunStatus, SyncMode
from scf_knowledge import (
    DeterministicEmbeddingClient,
    FixtureRerankerClient,
    KnowledgeService,
    SyncDirection,
)
from scf_knowledge.schedule import OpenRunError
from scf_mcp.client import MCPGatewayClient
from scf_mcp.reference_server import start_http_server
from scf_mcp.testing import FakeTransport, sample_connection, sample_transport
from scf_worker.adapters.gateway_fetcher import GatewayMcpResourceFetcher
from scf_worker.tasks.knowledge_mcp import run_sync

pytestmark = pytest.mark.usefixtures("pg_engine")

SLUG = "confluence-engineering"


@pytest.fixture
def pg_factory(pg_engine) -> Iterator[sessionmaker[Session]]:
    Base.metadata.create_all(pg_engine)
    try:
        yield sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)
    finally:
        Base.metadata.drop_all(pg_engine)


def _seed_source(
    factory: sessionmaker[Session],
    *,
    namespaces: tuple[str, ...] = ("engineering", "architecture"),
    status: str = "pending",
    last_synced_at: datetime | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    with factory() as session:
        ws = Workspace(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")
        session.add(ws)
        session.flush()
        source = KnowledgeSource(
            workspace_id=ws.id,
            kind=KnowledgeSourceKind.MCP,
            name=SLUG,
            uri=f"mcp://{SLUG}",
            sync_mode=SyncMode.SYNC_AND_INDEX,
            freshness_sla_minutes=30,
            last_synced_at=last_synced_at,
            config={
                "mcp_connection_id": SLUG,
                "allowed_namespaces": list(namespaces),
                "index_strategy": "sync_and_index",
                "index_status": status,
            },
        )
        session.add(source)
        session.flush()
        ids = (ws.id, source.id)
        session.commit()
    return ids


def _store(factory: sessionmaker[Session]) -> KnowledgeService:
    # Default embedding dimension matches the pgvector Vector(1536) column.
    return KnowledgeService.from_session_factory(
        factory, DeterministicEmbeddingClient(), FixtureRerankerClient()
    )


def _fetcher(transport: FakeTransport | None = None) -> GatewayMcpResourceFetcher:
    client = MCPGatewayClient(transport=transport or sample_transport())
    client.connect(sample_connection())
    return GatewayMcpResourceFetcher(client, connection_slug=SLUG)


def test_full_sync_persists_chunks_ledger_and_run(pg_factory: sessionmaker[Session]) -> None:
    _, src_id = _seed_source(pg_factory)
    report = run_sync(
        str(src_id),
        SyncDirection.full,
        session_factory=pg_factory,
        store=_store(pg_factory),
        fetcher=_fetcher(),
    )

    # AC4: finance is outside allowed_namespaces -> never enumerated (3, not 4).
    assert report.resources_seen == 3
    assert report.resources_indexed == 3
    assert report.error is None

    with pg_factory() as session:
        chunks = list(
            session.scalars(
                select(RetrievalChunk).where(RetrievalChunk.knowledge_source_id == src_id)
            )
        )
        assert chunks
        assert all(c.chunk_type.value == "mcp_resource" for c in chunks)
        assert all(c.weight == 1.0 for c in chunks)
        # AC10: provenance path mcp://{slug}/{uri} + metadata.
        assert all(c.path.startswith(f"mcp://{SLUG}/") for c in chunks)
        assert all(c.chunk_metadata.get("resource_uri") for c in chunks)
        assert all(
            c.chunk_metadata.get("source_uri", "").startswith(f"mcp://{SLUG}/") for c in chunks
        )
        # AC4: no finance resource leaked into the index.
        assert all("finance" not in c.path for c in chunks)
        # AC11: the fixture secret is redacted at rest.
        assert all("sk-fixture-secret-123" not in c.content for c in chunks)

        ledger = list(
            session.scalars(
                select(MCPIndexedResource).where(MCPIndexedResource.knowledge_source_id == src_id)
            )
        )
        assert len(ledger) == 3
        assert all(r.chunk_count > 0 and r.deleted_at is None for r in ledger)

        run = session.scalar(
            select(KnowledgeSyncRun).where(KnowledgeSyncRun.knowledge_source_id == src_id)
        )
        assert run is not None
        assert run.status is RunStatus.SUCCEEDED
        assert run.resources_seen == 3

        source = session.get(KnowledgeSource, src_id)
        assert source is not None
        assert source.config["index_status"] == "ready"
        assert source.last_synced_at is not None
        assert (source.chunk_count, source.file_count) == (len(chunks), 3)


def test_retrieval_is_index_served_with_zero_live_calls(
    pg_factory: sessionmaker[Session],
) -> None:
    ws_id, src_id = _seed_source(pg_factory)
    transport = sample_transport()
    run_sync(
        str(src_id),
        SyncDirection.full,
        session_factory=pg_factory,
        store=_store(pg_factory),
        fetcher=_fetcher(transport),
    )

    # Reset transport interaction state, then search the local index.
    transport.calls.clear()
    store = _store(pg_factory)
    results = store.search("rotate the vault token", KnowledgeScope(workspace_id=ws_id), k=5)

    assert results  # served from the persisted index
    assert any(c.chunk_type.value == "mcp_resource" for c in results)
    # AC9: no live MCP tool call happened during retrieval.
    assert transport.calls == []


def test_incremental_no_change_is_noop(pg_factory: sessionmaker[Session]) -> None:
    _, src_id = _seed_source(pg_factory)
    store = _store(pg_factory)
    run_sync(
        str(src_id), SyncDirection.full, session_factory=pg_factory, store=store, fetcher=_fetcher()
    )

    report = run_sync(
        str(src_id),
        SyncDirection.incremental,
        session_factory=pg_factory,
        store=store,
        fetcher=_fetcher(),
    )

    # No change-token from the fixture -> content-hash fallback skips all three.
    assert report.resources_skipped == 3
    assert report.resources_indexed == 0


def test_tombstone_removes_upstream_deleted_resource(pg_factory: sessionmaker[Session]) -> None:
    _, src_id = _seed_source(pg_factory, namespaces=("engineering",))
    store = _store(pg_factory)

    two = FakeTransport(
        resources=[
            MCPResource(uri="confluence://engineering/a", name="A", namespace="engineering"),
            MCPResource(uri="confluence://engineering/b", name="B", namespace="engineering"),
        ],
        contents={
            "confluence://engineering/a": "# A\n\nAlpha content.",
            "confluence://engineering/b": "# B\n\nBeta content.",
        },
    )
    run_sync(
        str(src_id),
        SyncDirection.full,
        session_factory=pg_factory,
        store=store,
        fetcher=_fetcher(two),
    )

    one = FakeTransport(
        resources=[
            MCPResource(uri="confluence://engineering/a", name="A", namespace="engineering")
        ],
        contents={"confluence://engineering/a": "# A\n\nAlpha content."},
    )
    report = run_sync(
        str(src_id),
        SyncDirection.incremental,
        session_factory=pg_factory,
        store=store,
        fetcher=_fetcher(one),
    )

    assert report.resources_deleted == 1
    with pg_factory() as session:
        rows = {
            r.resource_uri: r
            for r in session.scalars(
                select(MCPIndexedResource).where(MCPIndexedResource.knowledge_source_id == src_id)
            )
        }
        assert rows["confluence://engineering/b"].deleted_at is not None
        assert rows["confluence://engineering/b"].chunk_count == 0
        remaining = list(
            session.scalars(
                select(RetrievalChunk).where(RetrievalChunk.knowledge_source_id == src_id)
            )
        )
        assert all("/b" not in c.path for c in remaining)


def test_read_only_no_tool_calls_ever(pg_factory: sessionmaker[Session]) -> None:
    _, src_id = _seed_source(pg_factory)
    transport = sample_transport()
    store = _store(pg_factory)
    fetcher = _fetcher(transport)
    run_sync(
        str(src_id), SyncDirection.full, session_factory=pg_factory, store=store, fetcher=fetcher
    )
    run_sync(
        str(src_id),
        SyncDirection.incremental,
        session_factory=pg_factory,
        store=store,
        fetcher=fetcher,
    )
    # AC17: only resources/list + resources/read were used; no tool was invoked.
    assert transport.calls == []


# --------------------------------------------------------------------------- #
# The connection's real transport (#735)                                      #
# --------------------------------------------------------------------------- #


def _connect_source(
    factory: sessionmaker[Session],
    src_id: uuid.UUID,
    endpoint: str,
    auth: dict[str, str] | None = None,
) -> None:
    with factory() as session:
        source = session.get(KnowledgeSource, src_id)
        assert source is not None
        source.config = {
            **source.config,
            "connection": {
                "transport": "http",
                "endpoint": endpoint,
                "auth": auth or {"type": "none"},
            },
        }
        session.commit()


def _state(factory: sessionmaker[Session], src_id: uuid.UUID) -> tuple[str, int, str | None]:
    """The source's status, its number of chunks, and why its last run failed."""
    with factory() as session:
        source = session.get(KnowledgeSource, src_id)
        assert source is not None
        chunks = session.scalar(
            select(func.count())
            .select_from(RetrievalChunk)
            .where(RetrievalChunk.knowledge_source_id == src_id)
        )
        run = session.scalars(
            select(KnowledgeSyncRun)
            .where(KnowledgeSyncRun.knowledge_source_id == src_id)
            .order_by(KnowledgeSyncRun.started_at.desc())
        ).first()
        assert run is not None
        return source.config["index_status"], chunks or 0, run.error


def test_a_sync_reads_the_real_server_and_keeps_its_chunks_when_it_is_gone(
    pg_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_LIVE_TRANSPORT", "true")
    allowed = Settings(outbound_allowlist=["127.0.0.1"])
    monkeypatch.setattr(mcp_transport, "get_settings", lambda: allowed)
    _, src_id = _seed_source(pg_factory, namespaces=("engineering",))
    store = _store(pg_factory)
    server = start_http_server()
    try:
        _connect_source(pg_factory, src_id, server.url)
        run_sync(str(src_id), SyncDirection.full, session_factory=pg_factory, store=store)
    finally:
        server.shutdown()
    status, indexed, error = _state(pg_factory, src_id)
    assert (status, error) == ("ready", None)
    assert indexed > 0

    run_sync(str(src_id), SyncDirection.incremental, session_factory=pg_factory, store=store)

    status, kept, error = _state(pg_factory, src_id)
    assert (status, kept) == ("error", indexed)
    assert error


def test_a_sync_looks_its_token_up_in_the_sources_workspace(
    pg_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_LIVE_TRANSPORT", "true")
    looked_up: list[tuple[str | None, uuid.UUID | None]] = []
    monkeypatch.setattr(
        mcp_transport,
        "connection_token",
        lambda conn, workspace_id: looked_up.append((conn.auth.token_ref, workspace_id)),
    )
    ws_id, src_id = _seed_source(pg_factory)
    server = start_http_server()  # on loopback, which no operator allowed here
    try:
        _connect_source(
            pg_factory, src_id, server.url, {"type": "oauth", "token_ref": "secret://mcp/docs"}
        )
        run_sync(
            str(src_id), SyncDirection.full, session_factory=pg_factory, store=_store(pg_factory)
        )
    finally:
        server.shutdown()

    assert looked_up == [("secret://mcp/docs", ws_id)]
    status, chunks, error = _state(pg_factory, src_id)
    assert (status, chunks) == ("error", 0)
    assert "SsrfBlockedError" in (error or "")


@pytest.mark.parametrize(
    ("live", "reason"),
    [("false", "no live MCP transport configured"), ("true", "requires an endpoint")],
)
def test_a_source_whose_server_cannot_be_reached_says_why(
    pg_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, live: str, reason: str
) -> None:
    monkeypatch.setenv("MCP_LIVE_TRANSPORT", live)
    _, src_id = _seed_source(pg_factory)

    run_sync(str(src_id), SyncDirection.full, session_factory=pg_factory, store=_store(pg_factory))

    status, chunks, error = _state(pg_factory, src_id)
    assert (status, chunks) == ("error", 0)
    assert error is not None
    assert reason in error


def test_a_source_has_one_open_run_however_its_sync_is_asked_for(
    pg_factory: sessionmaker[Session],
) -> None:
    ws_id, src_id = _seed_source(pg_factory)
    with pg_factory() as session:
        session.add(
            KnowledgeSyncRun(workspace_id=ws_id, knowledge_source_id=src_id, status="pending")
        )
        session.commit()
    with pytest.raises(OpenRunError, match="is pending"):
        run_sync(
            str(src_id), SyncDirection.full, session_factory=pg_factory, store=_store(pg_factory)
        )


def test_a_server_that_lists_nothing_is_not_believed(pg_factory: sessionmaker[Session]) -> None:
    _, src_id = _seed_source(pg_factory)
    store = _store(pg_factory)
    kwargs = {"session_factory": pg_factory, "store": store}
    run_sync(str(src_id), SyncDirection.full, fetcher=_fetcher(), **kwargs)
    _, indexed, _ = _state(pg_factory, src_id)

    empty = _fetcher(FakeTransport(resources=[]))
    run_sync(str(src_id), SyncDirection.incremental, fetcher=empty, **kwargs)

    status, kept, error = _state(pg_factory, src_id)
    assert (status, kept) == ("error", indexed)
    assert error == "nothing was listed where there were 3 documents; they are kept"


def test_a_sync_does_not_switch_a_source_on_that_was_switched_off_meanwhile(
    pg_factory: sessionmaker[Session],
) -> None:
    ws_id, src_id = _seed_source(pg_factory)

    class SwitchedOff(FakeTransport):
        def list_resources(self, *args, **kwargs):
            with pg_factory() as session:
                source = session.get_one(KnowledgeSource, src_id)
                source.config = {**source.config, "index_status": "disabled"}
                session.commit()
            return super().list_resources(*args, **kwargs)

    listed = SwitchedOff(
        resources=[MCPResource(uri="confluence://engineering/p", namespace="engineering")],
        contents={"confluence://engineering/p": "Use the outbox pattern."},
    )
    store = _store(pg_factory)
    run_sync(
        str(src_id),
        SyncDirection.full,
        session_factory=pg_factory,
        store=store,
        fetcher=_fetcher(listed),
    )
    with pg_factory() as session:
        assert session.get_one(KnowledgeSource, src_id).config["index_status"] == "disabled"
        assert session.scalar(select(func.count()).select_from(RetrievalChunk)) == 1
    assert store.search("outbox pattern", KnowledgeScope(workspace_id=ws_id)) == []
