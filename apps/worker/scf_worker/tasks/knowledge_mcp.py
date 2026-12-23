"""F20 MCP sync-and-index Celery tasks.

* ``scf.knowledge.mcp_full_sync`` — full enumerate + reconcile.
* ``scf.knowledge.mcp_incremental_sync`` — skip unchanged by change-token/hash,
  still tombstone-sweep on a complete enumeration.

A web page or a feed (#778), a connected board and a shared drive (#780) are synced the same
way, by another fetcher. When a source is read again is
:mod:`~scf_worker.tasks.knowledge_refresh`'s business.

The heavy lifting is :class:`~scf_knowledge.mcp_indexer.McpSyncIndexer`; the
tasks are thin and delegate to :func:`run_sync`, which is pure-ish (all I/O
boundaries injectable) so it is tested directly against Postgres without a live
Celery/Redis broker. ``build_mcp_fetcher`` reaches the real server when
``MCP_LIVE_TRANSPORT`` is set, as in the API and the MCP gateway; without it a sync
ends in an error that says so. Tests may inject an in-memory fake.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.service import get_auth_service
from scf_api.observability.audit import AuditLog
from scf_api.security.ssrf import SsrfPinnedTransport
from scf_api.services.drives import open_source, service_client
from scf_api.services.pm_service import PMConnectionService
from scf_api.settings import get_settings
from scf_contracts import MCPCapabilities, MCPConnection
from scf_db.models import KnowledgeSource
from scf_db.models.enums import KnowledgeSourceKind
from scf_knowledge import (
    McpResourceChunker,
    McpSyncIndexer,
    SqlResourceLedger,
    SqlSyncRunRecorder,
    SyncDirection,
)
from scf_knowledge.drives import DriveFetcher
from scf_knowledge.fetch import WebClient
from scf_knowledge.mcp_chunking import McpResourceSnapshot
from scf_knowledge.mcp_indexer import (
    McpResourceChunkerProto,
    McpResourceFetcher,
    ResourceRef,
    SyncReport,
    server_token,
)
from scf_knowledge.schedule import OpenRunError
from scf_knowledge.sync import FileReading, redactor
from scf_knowledge.web_sources import drive_kind, read_by_fetcher, web_fetcher, web_format
from scf_worker.adapters.boards import WebTransport, board_fetcher
from scf_worker.adapters.gateway_fetcher import GatewayMcpResourceFetcher
from scf_worker.celery_app import celery_app
from scf_worker.indexer import build_knowledge_service

__all__ = [
    "build_mcp_fetcher",
    "mcp_full_sync",
    "mcp_full_sync_task",
    "mcp_incremental_sync",
    "mcp_incremental_sync_task",
    "run_sync",
]


#: The longest one file of a drive may take to come in.
DRIVE_SECONDS = 180.0


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def build_mcp_fetcher(descriptor: dict[str, Any]) -> McpResourceFetcher:
    """A read-only fetcher over the connection's own transport.

    Imported lazily so importing this module stays hermetic.
    """
    from scf_api.services.mcp_transport import connection_transport_factory
    from scf_mcp.client import MCPGatewayClient

    conn = MCPConnection(
        id=descriptor["slug"],
        name=descriptor["slug"],
        allowed_namespaces=descriptor["allowed_namespaces"],
        capabilities=MCPCapabilities(resources=True),
        **descriptor["connection"],
    )
    transport = None
    if os.environ.get("MCP_LIVE_TRANSPORT", "").strip().lower() in {"1", "true", "yes", "on"}:
        transport = connection_transport_factory()(conn, descriptor["workspace_id"])
    client = MCPGatewayClient(transport)
    client.connect(conn)
    return GatewayMcpResourceFetcher(client, connection_slug=conn.id)


class _NoFetcher:
    """Stands in for a fetcher that couldn't be built, so the sync records why."""

    def __init__(self, reason: Exception) -> None:
        self._reason = reason

    def list_resources(
        self, *, namespaces: list[str] | None, cursor: str | None
    ) -> tuple[list[ResourceRef], str | None]:
        raise self._reason

    def read_resource(self, uri: str) -> McpResourceSnapshot:
        raise self._reason


def _source_descriptor(session_factory: Callable[[], Any], source_id: UUID) -> dict[str, Any]:
    with session_factory() as session:
        source = session.get(KnowledgeSource, source_id)
        if source is None:
            raise LookupError(f"knowledge source {source_id} not found")
        config = dict(source.config or {})
        return {
            "workspace_id": source.workspace_id,
            "slug": config.get("mcp_connection_id") or source.name,
            "allowed_namespaces": list(config.get("allowed_namespaces") or []),
            "connection": config.get("connection") or {},
            "own": source if read_by_fetcher(source) else None,
        }


def _finalize_source(
    session_factory: Callable[[], Any], source_id: UUID, *, error: bool, feed_state: str | None
) -> None:
    with session_factory() as session:
        source = session.get(KnowledgeSource, source_id, with_for_update=True)
        if source is None:
            return
        config = dict(source.config or {})
        if source.kind == KnowledgeSourceKind.MCP:
            if config.get("index_status") != "disabled":  # while this sync ran
                config["index_status"] = "error" if error else "ready"
        elif not error:
            config["feed_state"] = feed_state
        source.config = config
        if not error:
            source.last_synced_at = datetime.now(UTC)
        session.commit()


def _web_client() -> WebClient:
    """For pages and feeds: public addresses only, whatever the operator allows elsewhere."""
    return WebClient(lambda inner: SsrfPinnedTransport(inner=inner))


def _service_client() -> WebClient:
    """For a service someone connected: a private address only if the operator allows it."""
    return service_client(get_settings())


def _connections(
    factory: Callable[[], Any], transport: WebTransport
) -> PMConnectionService:  # pragma: no cover - prod seam
    return PMConnectionService(
        session_factory=cast("sessionmaker[Session]", factory),
        vault=get_auth_service().vault,
        audit=AuditLog(),
        transport_factory=lambda _connection: transport,
    )


def run_sync(
    source_id: str,
    mode: SyncDirection,
    *,
    session_factory: Callable[[], Any] | None = None,
    store: Any | None = None,
    fetcher: McpResourceFetcher | None = None,
    chunker: McpResourceChunkerProto | None = None,
    run_id: str | None = None,
) -> SyncReport:
    """Execute one sync for ``source_id`` and persist its run + ledger rows.

    ``run_id`` is a run that is already running; without one it opens its own, or raises
    ``OpenRunError`` when the source has one.
    """
    from scf_db import create_session_factory

    factory = session_factory or create_session_factory()
    source_uuid = UUID(str(source_id))
    descriptor = _source_descriptor(factory, source_uuid)

    ledger = SqlResourceLedger(factory)
    own = descriptor["own"]
    client = None
    if own is not None and fetcher is None:
        if drive_kind(own):
            client = service_client(get_settings(), total_seconds=DRIVE_SECONDS)
        else:
            client = _web_client() if web_format(own) else _service_client()
    store = store if store is not None else build_knowledge_service()

    def known(uri: str) -> str | None:
        row = ledger.get(source_uuid, uri)
        return server_token(row.change_token) if row and row.deleted_at is None else None

    if client is not None and web_format(own):
        fetcher = web_fetcher(own, client, known)
    elif client is not None and drive_kind(own):
        try:
            drive = open_source(own, get_auth_service().vault, client)
            fetcher = DriveFetcher(drive, FileReading(store, str(source_uuid)))
        except ValueError as exc:
            fetcher = _NoFetcher(exc)
    elif client is not None:
        connections = _connections(factory, WebTransport(client))
        try:
            fetcher = chunker = board_fetcher(own, connections, redactor(store, str(source_uuid)))
        except ValueError as exc:
            fetcher = _NoFetcher(exc)
    elif fetcher is None:
        try:
            fetcher = build_mcp_fetcher(descriptor)
        except Exception as exc:  # e.g. no endpoint: a failed sync, with its reason
            fetcher = _NoFetcher(exc)

    indexer = McpSyncIndexer(
        fetcher=fetcher,
        chunker=chunker or McpResourceChunker(),
        indexer=store,
        ledger=ledger,
        runs=SqlSyncRunRecorder(factory),
        page_size=_int_env("MCP_INDEX_PAGE_SIZE", 100),
        max_resources=_int_env("MCP_INDEX_MAX_RESOURCES", 5000),
    )
    try:
        report = indexer.sync(
            source_id=source_uuid,
            workspace_id=descriptor["workspace_id"],
            connection_slug="" if own is not None else descriptor["slug"],
            allowed_namespaces=descriptor["allowed_namespaces"] or None,
            mode=mode,
            run_id=UUID(run_id) if run_id else None,
        )
    finally:
        if client is not None:
            client.close()
    if isinstance(fetcher, DriveFetcher):
        fetcher.done(complete=report.error is None and not report.sweep_skipped)
    _finalize_source(
        factory,
        source_uuid,
        error=report.error is not None,
        feed_state=getattr(fetcher, "state", None),
    )
    return report


def mcp_full_sync(source_id: str, **kwargs: Any) -> SyncReport:
    return run_sync(source_id, SyncDirection.full, **kwargs)


def mcp_incremental_sync(source_id: str, **kwargs: Any) -> SyncReport:
    return run_sync(source_id, SyncDirection.incremental, **kwargs)


# --------------------------------------------------------------------------- #
# Celery task wrappers                                                        #
# --------------------------------------------------------------------------- #


def _task(source_id: str, mode: SyncDirection) -> dict[str, Any]:
    try:
        return run_sync(source_id, mode).model_dump(mode="json")
    except OpenRunError as exc:  # it is being read right now
        return {"refused": True, "running_sync_run_id": str(exc.run_id)}


@celery_app.task(name="scf.knowledge.mcp_full_sync")
def mcp_full_sync_task(source_id: str) -> dict[str, Any]:
    return _task(source_id, SyncDirection.full)


@celery_app.task(name="scf.knowledge.mcp_incremental_sync")
def mcp_incremental_sync_task(source_id: str) -> dict[str, Any]:
    return _task(source_id, SyncDirection.incremental)
