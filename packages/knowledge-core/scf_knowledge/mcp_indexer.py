"""MCP sync-and-index pipeline (F20): list -> read -> chunk -> redact -> upsert.

:class:`McpSyncIndexer` composes F09 (the read-only gateway, via the
:class:`McpResourceFetcher` adapter) and F05 (chunking + the ``retrieval_chunk``
upsert store) into the periodic ingestion pipeline. It is engine-agnostic and
pure with respect to I/O: every boundary is a :class:`typing.Protocol`
(``fetcher`` / ``chunker`` / ``indexer`` store / ``ledger`` / ``runs``) so the
whole pipeline is unit-testable with in-memory fakes and reused identically from
a Celery task.

Deviation from the slice doc: the foundation's stores/service are *synchronous*
(``KnowledgeService.index`` etc. are sync, Celery tasks are sync), so the
protocols here are synchronous too (the slice sketched ``async``). The slice also
keyed the ledger on ``connection_id`` (UUID); we key on ``connection_slug`` to
match the in-memory connection identity used everywhere in the foundation.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, Field

from scf_contracts.dtos import Chunk, IndexResult
from scf_knowledge.chunking import CHUNKER_VERSION
from scf_knowledge.html_text import HtmlRefused
from scf_knowledge.mcp_chunking import (
    McpResourceSnapshot,
    provenance_uri,
)
from scf_knowledge.redaction import redact_secrets
from scf_knowledge.sync import documents_gone, embed_backlog, redactor, refresh_counts
from scf_knowledge.text import storable

_logger = logging.getLogger("scf_knowledge.mcp_indexer")

__all__ = [
    "ChunkIndexStore",
    "LedgerRow",
    "LeftOutError",
    "McpResourceChunkerProto",
    "McpResourceFetcher",
    "McpSyncIndexer",
    "ResourceLedger",
    "ResourceRef",
    "SyncDirection",
    "SyncReport",
    "SyncRunRecorder",
    "server_token",
]

#: Default safety / throughput knobs (overridable via env in the worker).
DEFAULT_PAGE_SIZE = 100
DEFAULT_MAX_RESOURCES = 5000
#: How many resources a running sync reads between two reports of its progress.
PROGRESS_EVERY = 25
#: The most left-out documents a report names.
SKIPPED_SAMPLE = 20
#: What a title is cut to; its column holds 1,024.
MAX_TITLE = 1000


def _now() -> datetime:
    return datetime.now(UTC)


class LeftOutError(ValueError):
    """What a fetcher's ``read_resource`` raises for a document that it can't read; the message
    is the reason. It stops no other, and what was read of it before stays."""


class SyncDirection(StrEnum):
    full = "full"
    incremental = "incremental"


class ResourceRef(BaseModel):
    """A resource enumerated from ``resources/list`` (server-side metadata only)."""

    uri: str
    namespace: str | None = None
    title: str | None = None
    mime_type: str | None = None
    change_token: str | None = None
    url: str | None = None


class LedgerRow(BaseModel):
    """The per-resource ledger record (mirror of ``mcp_indexed_resource``)."""

    knowledge_source_id: UUID
    resource_uri: str
    connection_slug: str
    mcp_connection_id: UUID | None = None
    namespace: str | None = None
    title: str | None = None
    mime_type: str | None = None
    change_token: str | None = None
    content_hash: str = ""
    chunk_count: int = 0
    byte_size: int = 0
    last_indexed_at: datetime | None = None
    deleted_at: datetime | None = None


class SyncReport(BaseModel):
    """Per-run reconciliation counters (mirror of ``knowledge_sync_run``)."""

    knowledge_source_id: UUID
    sync_run_id: UUID
    mode: SyncDirection
    resources_seen: int = 0
    resources_indexed: int = 0
    resources_skipped: int = 0
    resources_deleted: int = 0
    chunks_indexed: int = 0
    chunks_deleted: int = 0
    chunks_skipped: int = 0
    #: Rows embedded from the backlog (indexed before an embedder was configured).
    chunks_embedded: int = 0
    sweep_skipped: bool = False
    cap_hit: bool = False
    #: What was left out: how many for each reason, and a sample as ``"<uri> (<reason>)"``.
    files_skipped: dict[str, int] = Field(default_factory=dict)
    files_skipped_sample: list[str] = Field(default_factory=list)
    started_at: datetime = Field(default_factory=_now)
    finished_at: datetime | None = None
    error: str | None = None


# --------------------------------------------------------------------------- #
# Boundary protocols (fakeable in tests, SQLAlchemy/gateway impls in worker)   #
# --------------------------------------------------------------------------- #


class McpResourceFetcher(Protocol):
    """Read-only adapter over the F09 MCP gateway (namespace-scoped + audited).

    Other places are read through the same two methods (#778). Such a fetcher can also have
    ``partial``, true when its list is not everything the source has, so that what it leaves
    out is not taken as gone; ``skipped``, the documents it left out, each with a reason; and
    ``gone(uris)``, which of the documents its list left out are to be removed (all, without it).
    """

    def list_resources(
        self, *, namespaces: list[str] | None, cursor: str | None
    ) -> tuple[list[ResourceRef], str | None]: ...

    def read_resource(self, uri: str) -> McpResourceSnapshot: ...


class McpResourceChunkerProto(Protocol):
    def chunk(self, snapshot: McpResourceSnapshot) -> list[Chunk]: ...


class ChunkIndexStore(Protocol):
    """The F05 upsert surface (``KnowledgeService`` / ``PgVectorStore`` satisfy it)."""

    def index(self, source_id: str, chunks: list[Chunk]) -> IndexResult: ...

    def delete_source_paths(self, source_id: str, paths: Iterable[str]) -> int: ...

    def delete_stale(self, source_id: str, current: Mapping[str, Collection[str]]) -> int: ...


class ResourceLedger(Protocol):
    def get(self, source_id: UUID, resource_uri: str) -> LedgerRow | None: ...

    def upsert(self, row: LedgerRow, *, sync_run_id: UUID) -> None: ...

    def mark_seen(self, source_id: UUID, resource_uri: str, *, sync_run_id: UUID) -> None: ...

    def unseen(self, source_id: UUID, *, sync_run_id: UUID) -> list[str]: ...

    def tombstone_unseen(self, source_id: UUID, *, sync_run_id: UUID) -> list[str]: ...

    def live_count(self, source_id: UUID) -> int: ...

    def purge_source(self, source_id: UUID) -> int: ...


class SyncRunRecorder(Protocol):
    def open(self, *, source_id: UUID, workspace_id: UUID, mode: SyncDirection) -> UUID: ...

    def progress(self, report: SyncReport) -> None: ...

    def close(self, report: SyncReport) -> None: ...


# --------------------------------------------------------------------------- #
# Indexer                                                                      #
# --------------------------------------------------------------------------- #


class McpSyncIndexer:
    """Full / incremental MCP resource sync into the local hybrid index."""

    def __init__(
        self,
        *,
        fetcher: McpResourceFetcher,
        chunker: McpResourceChunkerProto,
        indexer: ChunkIndexStore,
        ledger: ResourceLedger,
        runs: SyncRunRecorder,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_resources: int = DEFAULT_MAX_RESOURCES,
    ) -> None:
        self._fetcher = fetcher
        self._chunker = chunker
        self._indexer = indexer
        self._ledger = ledger
        self._runs = runs
        self._page_size = page_size
        self._max_resources = max_resources

    def sync(
        self,
        *,
        source_id: UUID,
        workspace_id: UUID,
        connection_slug: str,
        allowed_namespaces: list[str] | None,
        mode: SyncDirection,
        mcp_connection_id: UUID | None = None,
        run_id: UUID | None = None,
    ) -> SyncReport:
        """One sync. ``run_id`` is the run it reports to; without one it opens its own."""
        if run_id is None:
            run_id = self._runs.open(source_id=source_id, workspace_id=workspace_id, mode=mode)
        report = SyncReport(knowledge_source_id=source_id, sync_run_id=run_id, mode=mode)
        source_id_str = str(source_id)

        complete = True
        try:
            cursor: str | None = None
            while True:
                if report.resources_seen >= self._max_resources:
                    report.cap_hit = True
                    complete = False
                    break
                refs, cursor = self._fetcher.list_resources(
                    namespaces=allowed_namespaces, cursor=cursor
                )

                hit_cap = False
                for ref in refs:
                    if report.resources_seen >= self._max_resources:
                        report.cap_hit = True
                        complete = False
                        hit_cap = True
                        break
                    report.resources_seen += 1
                    self._process(
                        ref,
                        source_id=source_id,
                        source_id_str=source_id_str,
                        connection_slug=connection_slug,
                        mcp_connection_id=mcp_connection_id,
                        run_id=run_id,
                        report=report,
                    )
                    if report.resources_seen % PROGRESS_EVERY == 0:
                        self._runs.progress(report)

                if hit_cap or not cursor:
                    break

            if getattr(self._fetcher, "partial", False):
                report.sweep_skipped = True
            elif complete:
                had = 0 if report.resources_seen else self._ledger.live_count(source_id)
                if had:  # a server that lists nothing at all is not to be trusted
                    raise ValueError(
                        f"nothing was listed where there were {had} documents; they are kept"
                    )
                self._sweep(source_id, source_id_str, connection_slug, run_id, report)
            else:
                report.sweep_skipped = True
            # Unchanged resources skip ``index`` entirely, so rows indexed before
            # an embedder was configured are embedded here, after the sweep.
            embedded, errors = embed_backlog(self._indexer, source_id_str)
            report.chunks_embedded += embedded
            if errors:  # the backlog retries next sync; it never fails this one
                _logger.warning("mcp sync %s: %d backlog rows not embedded", run_id, len(errors))
        except Exception as exc:
            # Record the failure on the run row, never crash beat. Without the sweep, what
            # is already indexed stays.
            report.error = redact_secrets(str(exc)) or type(exc).__name__
            report.sweep_skipped = True

        for uri, reason in getattr(self._fetcher, "skipped", ()):
            _skipped(report, uri, reason)
        refresh_counts(self._indexer, source_id_str)
        report.finished_at = _now()
        self._runs.close(report)
        return report

    # ------------------------------------------------------------------ #

    def _process(
        self,
        ref: ResourceRef,
        *,
        source_id: UUID,
        source_id_str: str,
        connection_slug: str,
        mcp_connection_id: UUID | None,
        run_id: UUID,
        report: SyncReport,
    ) -> None:
        existing = self._ledger.get(source_id, ref.uri)
        live = existing if (existing and existing.deleted_at is None) else None

        # Skip without reading when the server reports an unchanged change-token
        # that the current chunker indexed.
        token = ledger_token(ref.change_token)
        if live and token is not None and live.change_token == token:
            report.resources_skipped += 1
            report.chunks_skipped += live.chunk_count
            self._ledger.mark_seen(source_id, ref.uri, sync_run_id=run_id)
            return

        try:
            snapshot = self._fetcher.read_resource(ref.uri)
        except LeftOutError as exc:
            _skipped(report, ref.uri, str(exc))
            report.resources_skipped += 1
            if live:
                self._ledger.mark_seen(source_id, ref.uri, sync_run_id=run_id)
            return
        if snapshot.partial:  # not noted as read, so that the next sync tries again
            token = None
            if live and live.change_token is not None:  # what is indexed was read in full
                report.resources_skipped += 1
                report.chunks_skipped += live.chunk_count
                self._ledger.mark_seen(source_id, ref.uri, sync_run_id=run_id)
                return
        mask = redactor(self._indexer, source_id_str)
        redacted = mask(storable(snapshot.content))
        content_hash = _content_hash(connection_slug, ref.uri, redacted)

        # Fallback change detection: unchanged content -> no re-chunk / re-embed.
        if live and live.content_hash == content_hash:
            if live.change_token != token:
                self._ledger.upsert(
                    live.model_copy(update={"change_token": token}), sync_run_id=run_id
                )
            report.resources_skipped += 1
            report.chunks_skipped += live.chunk_count
            self._ledger.mark_seen(source_id, ref.uri, sync_run_id=run_id)
            return

        snapshot = snapshot.model_copy(
            update={
                "content": redacted,
                "connection_slug": connection_slug,
                "namespace": snapshot.namespace or ref.namespace,
                "title": mask(storable(snapshot.title or ref.title or ""))[:MAX_TITLE] or None,
                "url": snapshot.url or ref.url,
                "mime_type": snapshot.mime_type or ref.mime_type,
                "change_token": ref.change_token,
            }
        )
        try:
            chunks = self._chunker.chunk(snapshot)
        except HtmlRefused as exc:  # it stops no other; what was read of it before stays
            _skipped(report, ref.uri, str(exc))
            report.resources_skipped += 1
            if live:
                self._ledger.mark_seen(source_id, ref.uri, sync_run_id=run_id)
            return

        full_path = provenance_uri(connection_slug, ref.uri)
        if chunks:
            result = self._indexer.index(source_id_str, chunks)
            if result.errors:  # the old ones stay, and the next sync tries again
                report.error = report.error or "; ".join(result.errors[:5])
                if live:
                    self._ledger.mark_seen(source_id, ref.uri, sync_run_id=run_id)
                return
            report.chunks_indexed += result.indexed
        if live and live.chunk_count > 0:
            # What did not change stays as it is, so that no copy of it is kept as past.
            hashes = {chunk.content_hash or "" for chunk in chunks}
            report.chunks_deleted += self._indexer.delete_stale(source_id_str, {full_path: hashes})

        report.resources_indexed += 1
        self._ledger.upsert(
            LedgerRow(
                knowledge_source_id=source_id,
                resource_uri=ref.uri,
                connection_slug=connection_slug,
                mcp_connection_id=mcp_connection_id,
                namespace=snapshot.namespace,
                title=snapshot.title,
                mime_type=snapshot.mime_type,
                change_token=token,
                content_hash=content_hash,
                chunk_count=len(chunks),
                byte_size=len(redacted.encode("utf-8")),
                last_indexed_at=_now(),
                deleted_at=None,
            ),
            sync_run_id=run_id,
        )

    def _sweep(
        self,
        source_id: UUID,
        source_id_str: str,
        connection_slug: str,
        run_id: UUID,
        report: SyncReport,
    ) -> None:
        gone = getattr(self._fetcher, "gone", None)
        if gone is not None:
            unseen = self._ledger.unseen(source_id, sync_run_id=run_id)
            for uri in set(unseen).difference(gone(unseen)):
                self._ledger.mark_seen(source_id, uri, sync_run_id=run_id)
        purged_uris = self._ledger.tombstone_unseen(source_id, sync_run_id=run_id)
        for uri in purged_uris:
            full_path = provenance_uri(connection_slug, uri)
            documents_gone(self._indexer, source_id_str, [full_path])
            report.chunks_deleted += self._indexer.delete_source_paths(source_id_str, [full_path])
            report.resources_deleted += 1


def _skipped(report: SyncReport, uri: str, reason: str) -> None:
    report.files_skipped[reason] = report.files_skipped.get(reason, 0) + 1
    if len(report.files_skipped_sample) < SKIPPED_SAMPLE:
        report.files_skipped_sample.append(f"{uri} ({reason})")


def _content_hash(connection_slug: str, resource_uri: str, redacted_content: str) -> str:
    import hashlib

    # The chunker version is in the key, so a chunker change re-chunks each resource once.
    key = f"{CHUNKER_VERSION}\0{connection_slug}\0{resource_uri}\0{redacted_content}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def ledger_token(change_token: str | None) -> str | None:
    """A server change-token as the ledger keeps it: tied to the chunker version."""
    return None if change_token is None else f"{change_token}{_chunker_mark()}"


def server_token(ledger_token: str | None) -> str | None:
    """The server's change-token back from the ledger's; none if another chunker made it."""
    if ledger_token is None or not ledger_token.endswith(_chunker_mark()):
        return None
    return ledger_token.removesuffix(_chunker_mark())


def _chunker_mark() -> str:
    return f"#chunker-{CHUNKER_VERSION}"
