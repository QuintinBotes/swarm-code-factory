"""Knowledge / RAG router (Task 1.3 — knowledge-core).

Serves the hybrid-retrieval spine over HTTP:

* ``POST /knowledge/search`` — the proof-of-spine route: semantic (pgvector) +
  keyword (BM25) -> RRF fusion (k=60) -> cross-encoder rerank -> attributed
  top-k :class:`RetrievedChunk`.
* ``POST /knowledge/index`` — index a batch of chunks into a knowledge source.
* ``POST /knowledge/sync`` — full or incremental (git-diff) source sync
  (Task 1.4): full re-chunks + indexes a tree (pruning vanished files);
  incremental re-indexes only the files a git diff reports as changed. A
  checked-out tree and a GitHub tracker source (spec J §2.3) are enqueued for
  the worker; only inline ``files`` sync in the request.
* ``GET /knowledge/sources/{source_id}/sync`` — the source's latest enqueued
  sync and its progress.
* ``GET /knowledge/document`` — one document's chunks in order, capped at
  ``max_tokens`` (spec J §2.4.1, D-e; the ``knowledge_document`` MCP tool).
* ``DELETE /knowledge/sources/{source_id}`` — delete a source and its chunks, in
  the worker (#673).
* ``GET`` and ``PUT /knowledge/sources/{source_id}/reading`` — reading a source's
  documents for facts, off until an admin sets a daily limit (#760).
* ``POST /knowledge/documents`` and ``/documents/file`` — add a document from text or a
  file, and ``/documents/{id}/statements`` what it states (#777).
* ``GET /knowledge/sources`` — the workspace's sources with chunk counts,
  embedding coverage and freshness (the web knowledge page).

Handlers delegate to a :class:`KnowledgeService`. The default service is built
from the API's DB session factory with the *configured* production embedder and
reranker (spec J §2.5, ADR-0018): ``SCF_EMBEDDING_PROVIDER`` selects the
embedder (unset -> honest BM25-only search whose responses carry
``legs: ["bm25"]`` / ``vector_leg: "unconfigured"``; never the hash embedder)
and ``SCF_RERANK_PROVIDER`` defaults to ``none`` (``rerank: "off"``). Tests
swap in deterministic clients behind the same dependency via
``app.dependency_overrides``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from functools import lru_cache, partial
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field, SecretStr, model_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api._stubs import NotImplementedResponse
from scf_api.auth.rbac import Permission, PermissionDeniedError, ensure
from scf_api.auth.service import AuthServiceDep
from scf_api.auth.vault import SecretVault
from scf_api.db import get_session_factory
from scf_api.deps import (
    CurrentPrincipal,
    DbSession,
    Principal,
    SettingsDep,
    get_current_principal,
)
from scf_api.routers import world as world_router
from scf_api.routers._rbac import require_permission
from scf_api.schemas.knowledge import (
    DocumentAdded,
    DocumentIn,
    KnowledgeDocumentResponse,
    KnowledgeHistoryStart,
    KnowledgePassage,
    KnowledgeReading,
    KnowledgeReadingIn,
    KnowledgeSearchResponse,
    KnowledgeSourceSummary,
    KnowledgeSyncEnqueued,
    KnowledgeSyncRunStatus,
    StatementResult,
    StatementsIn,
    StatementsOut,
)
from scf_api.schemas.world import DocumentOut
from scf_api.security.ssrf import SsrfPinnedTransport, assert_safe_url, is_public_host
from scf_api.services.audit import SqlAuditWriter
from scf_api.services.context_service import (
    chunk_label,
    count_tokens,
    refuse_workspace_document,
    source_label,
)
from scf_api.services.drives import (
    Drive,
    check_address,
    first_names,
    forget_key,
    keep_key,
    open_place,
    service_client,
    with_key,
)
from scf_api.services.source_sync import (
    SYNC_CONNECTOR_TASK,
    SYNC_SOURCE_TASK,
    refresh_job,
    remember_root,
    start_run,
)
from scf_api.services.source_sync import local_root as _local_root
from scf_api.services.world_service import make_world_service, removal_key
from scf_api.settings import Settings, get_settings
from scf_contracts import (
    Chunk,
    IndexResult,
    KnowledgeScope,
)
from scf_contracts import ChunkType as ContractChunkType
from scf_contracts.audit import AuditEvent
from scf_contracts.dtos import Moment
from scf_contracts.enums import SyncMode
from scf_contracts.env import getenv
from scf_contracts.protocols import EmbeddingClient
from scf_db.models import (
    ChunkType,
    KnowledgeSource,
    KnowledgeSyncRun,
    RepositoryConnection,
    RetrievalChunk,
    RetrievalChunkPast,
    Workspace,
)
from scf_db.models.enums import KnowledgeSourceKind, PMConnectionStatus, RepoProvider
from scf_db.models.pm import PMConnection
from scf_db.models.world import WorldDocument
from scf_knowledge import (
    KnowledgeService,
    SearchTimeoutError,
    VectorLegUnconfiguredError,
    build_embedding_client_from_settings,
    build_reranker_from_settings,
    full_sync,
)
from scf_knowledge.allowance import reads_recordings, reads_scans
from scf_knowledge.chunking import csv_to_markdown
from scf_knowledge.history import HISTORY_SETTING, HistorySettings, history_starts
from scf_knowledge.html_text import HtmlPage, HtmlRefused, read_html
from scf_knowledge.schedule import OpenRunError, refuse_open_run, schedule
from scf_knowledge.stores import passage_tables, still_shared, there_at
from scf_knowledge.sync import (
    DEFAULT_MAX_FILE_BYTES,
    OutsideSyncRootError,
    check_ref,
    commit_limit,
    decode_text,
    embed_backlog,
    freshness_sla_minutes,
    is_stale,
    is_tracker_source,
    refresh_counts,
    resolve_sync_root,
    tracker_repo,
)
from scf_knowledge.text import strip_uri_credentials
from scf_knowledge.web_sources import (
    BOARD_TRACKERS,
    drive_kind,
    read_by_fetcher,
    web_format,
)
from scf_reader.client import READER_URL_ENV, readable
from scf_reader.kinds import (
    KINDS,
    MAX_FILE_BYTES,
    MAX_RECORDING_BYTES,
    MAX_TEXT_CHARS,
    Refused,
    is_picture,
    is_recording,
    kind_of,
)
from scf_world import WorldModelService
from scf_world.added import ADDED_NAME, ADDED_URI, add_document, add_statements, added_config
from scf_world.documents import (
    document_counts,
    pages_per_day,
    set_pages_per_day,
    set_read_recordings,
    set_read_scans,
    set_versions_kept,
    used_today,
    versions_kept,
)
from scf_world.uploads import add_upload, retry_upload

router = APIRouter(
    prefix="/knowledge",
    tags=["knowledge"],
    dependencies=[Depends(get_current_principal)],
    responses={501: {"model": NotImplementedResponse}},
)

# RBAC (Phase-2 bug fix r3): ``index`` and ``sync`` mutate the knowledge index,
# so they must authorize WRITE — a read-only ``viewer`` (and the ``agent-runner``,
# which lacks WRITE) is denied (403). ``search`` stays a READ open to any
# authenticated role. The gate yields the principal so the handler can still scope
# the source to the caller's workspace.
WriterDep = Annotated[Principal, Depends(require_permission(Permission.WRITE))]
ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]
AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]

#: Largest ``max_tokens`` one ``GET /knowledge/document`` may ask for.
MAX_DOCUMENT_TOKENS = 64_000

#: Most passages one search (``POST /knowledge/search``, MCP ``knowledge_search``) returns.
MAX_SEARCH_K = 50

#: The worker's ``scf_worker.syncer.delete_source_task``, by name: the API cannot import
#: the worker.
DELETE_SOURCE_TASK = "knowledge.delete_source"

#: The worker's ``scf_worker.world_reading`` task that indexes added documents, by name too.
INDEX_DOCUMENTS_TASK = "scf.knowledge.index_documents"

#: The routes whose bodies are documents, and the most such a body may hold: JSON can take
#: several times the bytes of the text in it.
DOCUMENTS_PATH = r"/knowledge/documents(/[^/]+/statements)?"
MAX_DOCUMENT_BODY_BYTES = 8 * 1024 * 1024
#: The route that takes files, which may be ones for the file reader (#784).
FILES_PATH = r"/knowledge/documents/file"
#: The files that can be added, by the end of their names.
TEXT_FILES = (".md", ".markdown", ".txt", ".html", ".htm", ".csv")

logger = logging.getLogger(__name__)


def enqueue_source_sync(source_id: str, **kwargs: Any) -> None:  # pragma: no cover - prod seam
    """Enqueue the worker sync of one source (monkeypatched in tests)."""
    from scf_api.services.mcp_index_service import _celery_app

    _celery_app().send_task(SYNC_SOURCE_TASK, args=[source_id], kwargs=kwargs)


def enqueue_connector_sync(
    source_id: str, sync_run_id: str
) -> None:  # pragma: no cover - prod seam
    """Enqueue the worker sync of a web page or feed (monkeypatched in tests)."""
    from scf_api.services.mcp_index_service import _celery_app

    _celery_app().send_task(
        SYNC_CONNECTOR_TASK, args=[source_id], kwargs={"sync_run_id": sync_run_id}
    )


def enqueue_source_delete(source_id: str, sync_run_id: str) -> None:  # pragma: no cover
    """Enqueue the worker's deletion of one source (monkeypatched in tests)."""
    from scf_api.services.mcp_index_service import _celery_app

    _celery_app().send_task(
        DELETE_SOURCE_TASK, args=[source_id], kwargs={"sync_run_id": sync_run_id}
    )


def enqueue_document_index() -> None:  # pragma: no cover - prod seam
    """Have the worker put added documents in search (monkeypatched in tests)."""
    from scf_api.services.mcp_index_service import _celery_app

    _celery_app().send_task(INDEX_DOCUMENTS_TASK)


# --------------------------------------------------------------------------- #
# Service dependency (overridable for tests / BYOK swap)                       #
# --------------------------------------------------------------------------- #


def _resolve_reranker_key(settings: Settings) -> str | None:
    """Resolve the BYOK reranker key for the configured provider (never logged).

    Read on demand from the process env (the integration lane's
    ``JINA_API_KEY`` / ``COHERE_API_KEY``) and handed straight to the client;
    the per-workspace encrypted vault (``SecretVault.get_secret``,
    ``APIKeyKind.MODEL_PROVIDER``) is the prod resolution behind this same seam.
    Returns ``None`` for the offline fixture / self-hosted providers so the
    default lane never requires a credential.
    """
    provider = (settings.rerank_provider or "none").strip().lower()
    if provider == "jina":
        return os.environ.get("JINA_API_KEY")
    if provider == "cohere":
        return os.environ.get("COHERE_API_KEY")
    return None


@lru_cache(maxsize=1)
def get_configured_embedder() -> EmbeddingClient | None:
    """Build (once) the configured production embedder, or ``None``.

    Split out of the service singleton so the API lifespan can warm it at
    startup: a bad embedder config (unknown provider, missing/mismatched
    dimension, unloadable local model) must refuse the *process* at boot
    (ADR-0018), not 500 every ``/knowledge/*`` call while health stays 200.
    Warming only the embedder avoids building the DB engine at boot. The
    base_url goes through the api's SSRF guard seam, and every request
    connects to the address the guard approved; the key is read from
    the env on demand, never stored on settings.
    """
    settings = get_settings()
    return build_embedding_client_from_settings(
        settings,
        api_key=getenv("SCF_EMBEDDING_API_KEY"),
        url_validator=partial(
            assert_safe_url,
            allow_private=settings.ssrf_allow_private,
            allowlist=settings.outbound_allowlist,
        ),
        transport=SsrfPinnedTransport(
            allow_private=settings.ssrf_allow_private, allowlist=settings.outbound_allowlist
        ),
    )


@lru_cache(maxsize=1)
def _knowledge_service_singleton() -> KnowledgeService:
    settings = get_settings()
    # ``build_reranker_from_settings`` returns None by default
    # (SCF_RERANK_PROVIDER=none -> rerank "off"), and only builds a budgeted,
    # SSRF-guarded live client when an operator opts in. The BYOK key is resolved
    # on demand and never stored on the settings object.
    reranker = build_reranker_from_settings(settings, api_key=_resolve_reranker_key(settings))
    return KnowledgeService.from_session_factory(
        get_session_factory(),
        get_configured_embedder(),
        reranker,
        rerank_candidates=settings.rerank_candidates,
        rerank_enabled=settings.rerank_enabled,
        rerank_budget_ms=settings.rerank_timeout_ms,
        search_timeout_ms=settings.knowledge_search_timeout_ms,
        removal_key=removal_key,
    )


def get_knowledge_service() -> KnowledgeService:
    """Return the process-wide knowledge service (override in tests via DI)."""
    return _knowledge_service_singleton()


def get_knowledge_session_factory() -> sessionmaker[Session]:
    """Session factory used to verify a source belongs to the caller's workspace.

    Separate (overridable) dependency so the tenant check reads the same database
    the :class:`KnowledgeService` writes to, including in-memory test backends.
    """
    return get_session_factory()


KnowledgeServiceDep = Annotated[KnowledgeService, Depends(get_knowledge_service)]
KnowledgeSessionFactoryDep = Annotated[
    sessionmaker[Session], Depends(get_knowledge_session_factory)
]


def _assert_source_in_workspace(
    factory: sessionmaker[Session], source_id: str, workspace_id: uuid.UUID
) -> KnowledgeSource:
    """Guard cross-tenant writes: a source must belong to the caller's workspace.

    Raises 404 (not 403) for a missing *or* foreign source so the endpoint never
    leaks the existence of another tenant's knowledge source.
    """
    try:
        source_uuid = uuid.UUID(str(source_id))
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="knowledge source not found"
        ) from exc
    with factory() as session:
        source = session.get(KnowledgeSource, source_uuid)
        if source is None or source.workspace_id != workspace_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="knowledge source not found",
            )
        return source


def _workspace_root(settings: Settings, workspace_id: uuid.UUID, root: str) -> str:
    """``root`` resolved inside the workspace's sync directory (403 otherwise).

    The directory is ``<SCF_KNOWLEDGE_SYNC_ROOT>/<workspace_id>``; a relative
    ``root`` is taken from it. Links are resolved before the containment check
    (:func:`~scf_knowledge.sync.resolve_sync_root`, which the worker repeats),
    so neither ``..`` nor a link can reach a path outside it.
    """
    if not settings.knowledge_sync_root:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="reading a server path is disabled (SCF_KNOWLEDGE_SYNC_ROOT is unset)",
        )
    try:
        return resolve_sync_root(settings.knowledge_sync_root, workspace_id, root)
    except OutsideSyncRootError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


# --------------------------------------------------------------------------- #
# Request bodies                                                              #
# --------------------------------------------------------------------------- #


class SearchRequest(BaseModel):
    """Body for ``POST /knowledge/search``."""

    query: str
    scope: KnowledgeScope = Field(default_factory=KnowledgeScope)
    k: int = Field(default=10, ge=1, le=MAX_SEARCH_K)
    # Results to skip: a page's ``next_offset`` reads the next page.
    offset: int = Field(default=0, ge=0, le=1_000)
    # Strict vector requirement (ADR-0018): when true, a search with no
    # configured embedder refuses with 503 instead of answering BM25-only.
    require_vector: bool = False
    #: Search what the documents said at this moment instead of now (#781).
    at: Moment | None = None


class IndexRequest(BaseModel):
    """Body for ``POST /knowledge/index``."""

    source_id: str
    chunks: list[Chunk] = Field(default_factory=list)


class SyncRequest(BaseModel):
    """Body for ``POST /knowledge/sync``.

    Full sync accepts either inline ``files`` (``{path: content}``) or a
    checked-out ``root`` directory. Incremental sync requires a ``root`` plus a
    ``base_ref`` to diff against (and an optional ``head_ref``). ``root`` must
    lie inside the workspace's sync directory (see :func:`_workspace_root`).
    """

    source_id: str
    mode: SyncMode = SyncMode.FULL
    files: dict[str, str] | None = None
    root: str | None = None
    base_ref: str | None = None
    head_ref: str | None = None
    prune: bool = True


# --------------------------------------------------------------------------- #
# Routes                                                                      #
# --------------------------------------------------------------------------- #


@router.post("/search", response_model=KnowledgeSearchResponse)
def search(
    svc: KnowledgeServiceDep, principal: CurrentPrincipal, request: SearchRequest
) -> KnowledgeSearchResponse:
    # Per-workspace isolation (mandatory): the caller may only search their own
    # workspace. Any ``workspace_id`` in the request scope is overridden so a
    # client cannot read another tenant's knowledge, and a default (empty) scope
    # never spans all workspaces.
    scope = KnowledgeScope.model_validate(
        request.scope.model_dump()
        | {"workspace_id": principal.workspace_id, "at": request.at or request.scope.at}
        # An agent gets those with its run's brief, where the repository decides.
        | ({"workspace_documents": False} if principal.agent else {})
    )
    if request.require_vector and not svc.vector_configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "vector search is unconfigured (set SCF_EMBEDDING_PROVIDER); "
                "BM25-only search remains available without require_vector"
            ),
        )
    try:
        page = svc.search_page(request.query, scope, k=request.k, offset=request.offset)
    except (VectorLegUnconfiguredError, SearchTimeoutError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    # The envelope names what *this call* did: a configured reranker whose
    # call degraded to weighted-RRF (every rerank_score None) reports
    # "fallback", not the provider name. Derived from this call's own
    # page — never svc.last_rerank, which a concurrent request on the
    # shared singleton can overwrite.
    rerank = svc.rerank_status
    if rerank != "off" and page.rerank_fell_back:
        rerank = "fallback"
    return KnowledgeSearchResponse(
        results=[
            KnowledgePassage(**chunk.model_dump(), source=chunk_label(chunk))
            for chunk in page.results
        ],
        legs=svc.legs,
        vector_leg=svc.vector_leg,
        rerank=rerank,
        at=scope.at,
        history_starts=[
            KnowledgeHistoryStart(**start._asdict()) for start in svc.history_starts(scope)
        ]
        if scope.at is not None
        else [],
        next_offset=request.offset + len(page.results) if page.more else None,
    )


@router.post("/index", response_model=IndexResult)
def index(
    svc: KnowledgeServiceDep,
    factory: KnowledgeSessionFactoryDep,
    principal: WriterDep,
    request: IndexRequest,
) -> IndexResult:
    _assert_source_in_workspace(factory, request.source_id, principal.workspace_id)
    result = svc.index(request.source_id, request.chunks)
    embedded, errors = embed_backlog(svc, request.source_id)
    refresh_counts(svc, request.source_id)
    return result.model_copy(
        update={"updated": result.updated + embedded, "errors": [*result.errors, *errors]}
    )


@router.post("/sync", response_model=IndexResult | KnowledgeSyncEnqueued)
def sync(
    svc: KnowledgeServiceDep,
    factory: KnowledgeSessionFactoryDep,
    principal: WriterDep,
    request: SyncRequest,
    response: Response,
    settings: SettingsDep,
) -> IndexResult | KnowledgeSyncEnqueued:
    """Full or incremental (git-diff) sync of a knowledge source.

    A GitHub tracker source reads GitHub through the workspace's connection,
    and a checked-out ``root`` can be any size, so both are enqueued for the
    worker (202); the run reports its progress and its failure at
    ``GET /knowledge/sources/{id}/sync``. Inline ``files`` sync in the request.
    A local checkout source syncs its own ``root`` when the request names none, and a
    repository's the one it was last synced from. A web page, a feed and a board need only their id.
    """
    source = _assert_source_in_workspace(factory, request.source_id, principal.workspace_id)
    with factory() as session:
        _refuse_open_run(session, source.id)
    if is_tracker_source(source):
        run_id = _enqueue_run(
            factory,
            source,
            SyncMode.FULL,
            lambda run_id: enqueue_source_sync(str(source.id), sync_run_id=run_id),
        )
        response.status_code = status.HTTP_202_ACCEPTED
        return KnowledgeSyncEnqueued(source_id=str(source.id), sync_run_id=str(run_id))
    if read_by_fetcher(source):
        run_id = _sync_connector(factory, source)
        response.status_code = status.HTTP_202_ACCEPTED
        return KnowledgeSyncEnqueued(source_id=str(source.id), sync_run_id=str(run_id))
    wanted = request.root or (_own_root(source) if request.files is None else None)
    try:
        # A stored root is resolved again on every sync, so a link put in its place is refused.
        root = _workspace_root(settings, principal.workspace_id, wanted) if wanted else None
        # A missing root would sync as an empty tree and prune the whole index (#563).
        if root is not None and not os.path.isdir(root):
            raise ValueError("root is missing or not a directory")
        commit_limit(source.config)  # a bad config is refused now, not in the worker
        check_ref(request.base_ref)
        check_ref(request.head_ref)
    except ValueError as exc:  # bad ref / config surfaced as 422
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    if request.mode == SyncMode.INCREMENTAL:
        if not root or not request.base_ref:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="incremental sync requires 'root' and 'base_ref'",
            )
    elif request.files is not None:
        with factory() as session:  # inline files are no commit, also when this fails halfway
            session.get_one(KnowledgeSource, source.id).last_synced_commit = None
            session.commit()
        result = full_sync(svc, request.source_id, request.files, prune=request.prune)
        if not result.errors:  # a sync that reported errors is not fresh
            _record_sync(factory, source.id)
        return result
    elif not root:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="full sync requires either 'files' or 'root'",
        )
    if _local_root(source) is None:
        base = _workspace_root(settings, principal.workspace_id, "")
        with factory() as session:
            kept = session.get(KnowledgeSource, source.id, with_for_update=True)
            if kept is not None:
                remember_root(kept, os.path.relpath(root, base), prune=request.prune)
                session.commit()
    run_id = _enqueue_tree_sync(factory, source, request, root)
    response.status_code = status.HTTP_202_ACCEPTED
    return KnowledgeSyncEnqueued(source_id=str(source.id), sync_run_id=str(run_id))


def _sync_connector(factory: sessionmaker[Session], source: KnowledgeSource) -> uuid.UUID:
    return _enqueue_run(
        factory,
        source,
        SyncMode.INCREMENTAL,
        lambda run_id: enqueue_connector_sync(str(source.id), run_id),
    )


def _enqueue_tree_sync(
    factory: sessionmaker[Session], source: KnowledgeSource, request: SyncRequest, root: str
) -> uuid.UUID:
    """Record a pending run and hand the worker the root already resolved here."""
    mode = SyncMode.INCREMENTAL if request.mode == SyncMode.INCREMENTAL else SyncMode.FULL
    return _enqueue_run(
        factory,
        source,
        mode,
        lambda run_id: enqueue_source_sync(
            str(source.id),
            root=root,
            mode=mode.value,
            base_ref=request.base_ref,
            head_ref=request.head_ref,
            prune=request.prune,
            sync_run_id=run_id,
            retry_slow=mode is SyncMode.FULL,
        ),
    )


def _enqueue_run(
    factory: sessionmaker[Session],
    source: KnowledgeSource,
    mode: SyncMode,
    enqueue: Callable[[str], None],
    audit: AuditEvent | None = None,
) -> uuid.UUID:
    """Record a pending run of ``source`` (and ``audit``), then ``enqueue`` it by id."""
    try:
        return start_run(factory, source.id, mode, enqueue, audit)
    except LookupError as exc:  # deleted since the caller read it
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="knowledge source not found"
        ) from exc
    except OpenRunError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


def _refuse_open_run(session: Session, source_id: uuid.UUID) -> None:
    """409 naming the source's pending or running sync run, when it has one (#560)."""
    try:
        refuse_open_run(session, source_id)
    except OpenRunError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


def _record_sync(factory: sessionmaker[Session], source_id: uuid.UUID) -> None:
    """Stamp ``last_synced_at`` after a sync that succeeded (never after a failure)."""
    with factory() as session:
        source = session.get(KnowledgeSource, source_id)
        if source is not None:
            source.last_synced_at = datetime.now(UTC)
            session.commit()


def _utc(moment: datetime | None) -> datetime | None:
    """A stored time as UTC (``last_synced_at`` is a naive UTC column)."""
    if moment is None or moment.tzinfo is not None:
        return moment
    return moment.replace(tzinfo=UTC)


@router.get("/sources", response_model=list[KnowledgeSourceSummary])
def sources(
    principal: ReaderDep, factory: KnowledgeSessionFactoryDep
) -> list[KnowledgeSourceSummary]:
    """The caller's knowledge sources by name, with counts and freshness (READ).

    The counts are those its last sync stored (#675), never an aggregate over
    its chunks. ``config`` stays server-side except ``config.tracker``;
    the uri loses its credentials. ``syncable`` is what ``POST /knowledge/sync``
    can sync with only a source id (a GitHub tracker or a local checkout source).
    """
    stmt = (
        select(KnowledgeSource)
        .where(KnowledgeSource.workspace_id == principal.workspace_id)
        .order_by(KnowledgeSource.name, KnowledgeSource.id)
    )
    newest = (
        select(
            KnowledgeSyncRun.knowledge_source_id.label("source_id"),
            func.max(KnowledgeSyncRun.created_at).label("created_at"),
        )
        .where(KnowledgeSyncRun.workspace_id == principal.workspace_id)
        .group_by(KnowledgeSyncRun.knowledge_source_id)
        .subquery()
    )
    now = datetime.now(UTC)
    with factory() as session:
        runs = {
            run.knowledge_source_id: run
            for run in session.scalars(
                select(KnowledgeSyncRun).join(
                    newest,
                    and_(
                        KnowledgeSyncRun.knowledge_source_id == newest.c.source_id,
                        KnowledgeSyncRun.created_at == newest.c.created_at,
                    ),
                )
            )
        }
        return [_summary(source, now, runs.get(source.id)) for source in session.scalars(stmt)]


def _summary(
    source: KnowledgeSource, now: datetime, run: KnowledgeSyncRun | None = None
) -> KnowledgeSourceSummary:
    tracker = (source.config or {}).get("tracker")
    return KnowledgeSourceSummary(
        id=str(source.id),
        name=source.name,
        kind=source.kind.value,
        uri=strip_uri_credentials(source.uri),
        tracker=tracker if isinstance(tracker, str) else None,
        drive=drive_kind(source),
        syncable=syncable(source),
        sync_mode=source.sync_mode.value,
        sync_status=run.status.value if run else None,
        sync_error=run.error if run else None,
        web_format=web_format(source),
        refresh_minutes=source.refresh_minutes,
        next_refresh_at=_utc(source.next_refresh_at),
        failures=source.failures,
        last_synced_at=_utc(source.last_synced_at),
        last_synced_commit=source.last_synced_commit,
        freshness_sla_minutes=freshness_sla_minutes(source),
        stale=is_stale(source, now),
        chunk_count=source.chunk_count,
        embedded_chunk_count=source.embedded_chunk_count,
        file_count=source.file_count,
        newest_chunk_at=_utc(source.newest_chunk_at),
    )


@router.get("/sources/{source_id}/sync", response_model=KnowledgeSyncRunStatus | None)
def source_sync(
    principal: ReaderDep, source_id: str, factory: KnowledgeSessionFactoryDep
) -> KnowledgeSyncRunStatus | None:
    """The source's latest enqueued sync and its progress, ``null`` before any (READ)."""
    source = _assert_source_in_workspace(factory, source_id, principal.workspace_id)
    with factory() as session:
        run = session.scalars(
            select(KnowledgeSyncRun)
            .where(
                KnowledgeSyncRun.knowledge_source_id == source.id,
                KnowledgeSyncRun.workspace_id == principal.workspace_id,
            )
            .order_by(KnowledgeSyncRun.created_at.desc())
            .limit(1)
        ).first()
    if run is None:
        return None
    return KnowledgeSyncRunStatus(
        id=str(run.id),
        mode=run.mode.value,
        status=run.status.value,
        resources_seen=run.resources_seen,
        resources_skipped=run.resources_skipped,
        files_skipped=run.files_skipped or {},
        files_skipped_sample=run.files_skipped_sample or [],
        chunks_indexed=run.chunks_indexed,
        chunks_skipped=run.chunks_skipped,
        chunks_deleted=run.chunks_deleted,
        error=run.error,
        created_at=_utc(run.created_at),
        started_at=_utc(run.started_at),
        finished_at=_utc(run.finished_at),
    )


@router.get("/sources/{source_id}/reading", response_model=KnowledgeReading)
def source_reading(
    principal: ReaderDep, source_id: str, factory: KnowledgeSessionFactoryDep
) -> KnowledgeReading:
    """Whether a source's documents are read for facts, with today's use and the cost (READ)."""
    source = _assert_source_in_workspace(factory, source_id, principal.workspace_id)
    with factory() as session:
        return _reading(session, source)


@router.put("/sources/{source_id}/reading", response_model=KnowledgeReading)
def set_source_reading(
    principal: AdminDep,
    source_id: str,
    request: KnowledgeReadingIn,
    factory: KnowledgeSessionFactoryDep,
) -> KnowledgeReading:
    """Set how many pages of a source are read for facts a day; 0 switches it off (ADMIN).

    The worker queues the source's documents within a minute. Saving a limit also tries
    the documents again that had failed or were waiting for the next day.
    """
    found = _assert_source_in_workspace(factory, source_id, principal.workspace_id)
    with factory() as session:
        source = session.get_one(KnowledgeSource, found.id, with_for_update=True)
        before = _reading_settings(source)
        set_pages_per_day(session, source, request.pages_per_day)
        if request.versions_kept is not None:
            set_versions_kept(session, source, request.versions_kept)
        if request.read_scans is not None:
            set_read_scans(source, request.read_scans)
        if request.read_recordings is not None:
            if request.read_recordings and source.uri != ADDED_URI:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"only recordings at the source {ADDED_NAME!r} are read",
                )
            set_read_recordings(source, request.read_recordings)
        after = _reading_settings(source)
        if after != before and (after["read_scans"] or before["read_scans"]):
            # The next push looks at every scan again, not only at those it changed.
            source.last_synced_commit = None
        SqlAuditWriter(session).emit(
            AuditEvent(
                workspace_id=principal.workspace_id,
                action="knowledge_source.reading_changed",
                actor_id=principal.user_id,
                target_type="knowledge_source",
                target_id=source.id,
                before=before,
                after=after,
            )
        )
        session.commit()
        return _reading(session, source)


def _reading_settings(source: KnowledgeSource) -> dict[str, Any]:
    return {
        "pages_per_day": pages_per_day(source.config),
        "versions_kept": versions_kept(source.config),
        "read_scans": reads_scans(source.config),
        "read_recordings": reads_recordings(source.config),
    }


def _reading(session: Session, source: KnowledgeSource) -> KnowledgeReading:
    from scf_agent.providers import ModelClientConfig

    documents, cost = document_counts(session, source.id)
    return KnowledgeReading(
        **_reading_settings(source),
        pages_today=used_today(session, source.id, now=datetime.now(UTC)),
        cost_usd=float(cost),
        documents=documents,
        model_configured=ModelClientConfig.from_env() is not None,
    )


# --------------------------------------------------------------------------- #
# Documents that a person or a program adds (#777)                            #
# --------------------------------------------------------------------------- #


def _document_writer(principal: WriterDep) -> Principal:
    """WRITE, and no agent: what is added can become facts that nobody decided on."""
    if principal.agent:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="an agent adds no documents or facts: it suggests, with world_remember",
        )
    return principal


DocumentWriterDep = Annotated[Principal, Depends(_document_writer)]


async def _file_body(request: Request) -> bytes:
    return await request.body()


@router.post("/documents", response_model=DocumentAdded, status_code=status.HTTP_202_ACCEPTED)
def add_text(
    principal: DocumentWriterDep, session: DbSession, request: DocumentIn
) -> DocumentAdded:
    """Add a document from text (WRITE); ask about it at ``GET /world/documents/{id}``.

    The worker puts it in search. The same text, or the same text under one ``client_ref``,
    is added once; other text under that ``client_ref`` is a new version. Its facts are
    read when the source they all belong to is switched on for that.
    """
    if len(request.text.encode("utf-8", "replace")) > DEFAULT_MAX_FILE_BYTES:
        raise _too_large()
    title, text = (
        _read_html(request.text) if request.format == "html" else HtmlPage(None, request.text)
    )
    return _add_document(principal, session, text, request.title or title, request.client_ref)


@router.post("/documents/file", response_model=DocumentAdded, status_code=status.HTTP_202_ACCEPTED)
def add_file(
    principal: DocumentWriterDep,
    session: DbSession,
    name: Annotated[str, Query(min_length=1, max_length=255)],
    body: Annotated[bytes, Depends(_file_body)],
    client_ref: Annotated[str | None, Query(max_length=512)] = None,
) -> DocumentAdded:
    """Add a text, Markdown, HTML, CSV, PDF or Office file, sent as the request's body (WRITE).

    As ``POST /knowledge/documents``. 413 when it is too large, 415 when it is of another
    kind, or its content is not what its name says. A PDF or Office file is kept until the
    file reader has read it; 503 when there is none.
    """
    suffix = os.path.splitext(name)[1].lower()
    if readable(name):
        return _add_upload(principal, session, name, body, client_ref)
    if suffix not in TEXT_FILES:
        others = (
            end
            for end, kind in KINDS.items()
            if kind.document and not (kind.picture or kind.recording)
        )
        files = [*TEXT_FILES, *others]
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"{suffix or 'a file without an ending'} can't be added; "
            f"these can: {', '.join(files)}",
        )
    if len(body) > DEFAULT_MAX_FILE_BYTES:
        raise _too_large()
    if suffix in (".html", ".htm") and b"\0" not in body:
        title, text = _read_html(body)
    else:
        decoded, _ = decode_text(body)
        if decoded is None or body.startswith(b"%PDF-"):
            raise HTTPException(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                detail="this is not a text file in UTF-8 or UTF-16",
            )
        text, title = csv_to_markdown(decoded) if suffix == ".csv" else decoded, None
        if len(text) > MAX_TEXT_CHARS:  # a table is larger than its rows
            raise _too_large()
    return _add_document(principal, session, text, title or name, client_ref)


def _read_html(source: str | bytes) -> HtmlPage:
    try:
        page = read_html(source)
    except HtmlRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"it can't be read: {exc}"
        ) from exc
    if len(page.text.encode("utf-8", "replace")) > DEFAULT_MAX_FILE_BYTES:
        raise _too_large()
    return page


def _too_large(limit: int = DEFAULT_MAX_FILE_BYTES) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        detail=f"it is larger than {limit:,} bytes",
    )


def _add_upload(
    principal: Principal, session: Session, name: str, body: bytes, client_ref: str | None
) -> DocumentAdded:
    if not os.environ.get(READER_URL_ENV):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="the file reader is not set up, so only text files can be added",
        )
    recording = is_recording(name)
    if len(body) > (limit := MAX_RECORDING_BYTES if recording else MAX_FILE_BYTES):
        raise _too_large(limit)
    try:
        kind_of(name, body)
    except Refused as exc:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail=str(exc)
        ) from None
    config = added_config(session, principal.workspace_id)
    if (is_picture(name) and not reads_scans(config)) or (
        recording and not reads_recordings(config)
    ):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"{'recordings' if recording else 'pictures'} are not read: "
            "an admin can switch that on, "
            f"with a daily limit, at the source {ADDED_NAME!r}",
        )
    world = make_world_service(session)
    with world_router._world_errors():
        document, created = add_upload(
            world,
            principal.workspace_id,
            name=name,
            data=body,
            client_ref=client_ref,
            added_by=str(principal.user_id),
        )
    return _added(principal, world, document, created)


def _add_document(
    principal: Principal,
    session: Session,
    text: str,
    title: str | None,
    client_ref: str | None,
) -> DocumentAdded:
    world = make_world_service(session)
    with world_router._world_errors():
        document, created = add_document(
            world,
            principal.workspace_id,
            text=text,
            title=title,
            client_ref=client_ref,
            added_by=str(principal.user_id),
        )
    return _added(principal, world, document, created)


def _added(
    principal: Principal, world: WorldModelService, document: WorldDocument, created: bool
) -> DocumentAdded:
    """Audit and commit a document that was added, and have the worker look at it."""
    if created:
        world_router._audit(
            world,
            principal,
            "document_added",
            target_type="world_document",
            target_id=document.id,
            details={"version": document.version},
        )
    world.session.commit()
    if created or document.text is None:
        _index_soon()
    return DocumentAdded(created=created, document=world_router._document_out(document))


def _index_soon() -> None:
    try:
        enqueue_document_index()
    except Exception:  # the worker's sweep finds it within a minute
        logger.warning("could not enqueue indexing an added document", exc_info=True)


@router.post("/documents/{document_id}/retry", response_model=DocumentOut)
def retry_document(
    principal: DocumentWriterDep, session: DbSession, document_id: uuid.UUID
) -> DocumentOut:
    """Read an uploaded file that could not be read again (WRITE); 409 when it isn't kept."""
    world = make_world_service(session)
    document = world_router._document(world, principal, document_id)
    with world_router._world_errors():
        retry_upload(world, document)
    session.commit()
    _index_soon()
    return world_router._document_out(document)


@router.post("/documents/{document_id}/statements", response_model=StatementsOut)
def add_document_statements(
    principal: DocumentWriterDep, session: DbSession, document_id: uuid.UUID, request: StatementsIn
) -> StatementsOut:
    """Record what a document states (WRITE): up to 500 statements, each with its quote.

    Each has the form that a reading gives (``quote``, ``subject``, ``phrase``, and
    ``object`` or ``value``; ``time`` when stated) and is checked against the document as
    one read from it. One that fails says why, and the rest are kept.
    """
    world = make_world_service(session)
    document = world_router._document(world, principal, document_id)
    with world_router._world_errors():
        outcomes = add_statements(world, document, request.statements, actor=str(principal.user_id))
    counts = Counter(outcome.status for outcome in outcomes)
    world_router._audit(
        world,
        principal,
        "statements_added",
        target_type="world_document",
        target_id=document_id,
        details=dict(counts),
    )
    session.commit()
    return StatementsOut(
        items=[StatementResult.model_validate(asdict(outcome)) for outcome in outcomes]
    )


@router.delete(
    "/sources/{source_id}",
    response_model=KnowledgeSyncEnqueued,
    status_code=status.HTTP_202_ACCEPTED,
)
def delete_source(
    principal: WriterDep, source_id: str, factory: KnowledgeSessionFactoryDep
) -> KnowledgeSyncEnqueued:
    """Delete a source with its chunks and sync history (WRITE, as creating one is).

    A source can hold hundreds of thousands of chunks, so the worker deletes them
    (202) and the source stays listed until it is done. The deletion is a run of
    the source: refused with 409 while another is open, it refuses a sync the same
    way. After a failed one, deleting again carries on.
    """
    source = _assert_source_in_workspace(factory, source_id, principal.workspace_id)
    run_id = _enqueue_run(
        factory,
        source,
        SyncMode.FULL,
        lambda run_id: enqueue_source_delete(str(source.id), run_id),
        audit=AuditEvent(
            workspace_id=principal.workspace_id,
            action="knowledge_source.delete_requested",
            actor_id=principal.user_id,
            target_type="knowledge_source",
            target_id=source.id,
            before={
                "name": source.name,
                "kind": source.kind.value,
                "uri": strip_uri_credentials(source.uri),
            },
        ),
    )
    return KnowledgeSyncEnqueued(source_id=str(source.id), sync_run_id=str(run_id))


def syncable(source: KnowledgeSource) -> bool:
    """Whether a person can start its sync: the others follow a push or their own schedule."""
    return is_tracker_source(source) or read_by_fetcher(source) or _own_root(source) is not None


def _own_root(source: KnowledgeSource) -> str | None:
    """The checkout a sync reads when it names none: its own, or the one used last."""
    if (root := _local_root(source)) is not None:
        return root
    root = ((source.config or {}).get("last_sync") or {}).get("root")
    return root if isinstance(root, str) else None


#: Hourly, daily or weekly.
RefreshMinutes = Literal[60, 1440, 10080]


class SourceCreateRequest(BaseModel):
    """Body for ``POST /knowledge/sources``: a repository source on a connection, or a
    local checkout source named by its ``root`` in the workspace's sync directory, or a
    web page or feed by its ``url``, or the issues of a connected GitLab or Jira board, or
    a shared drive or cloud storage with its key.
    ``content`` says what of a connected repository is read: its files, or its issues and
    pull requests."""

    repository_connection_id: uuid.UUID | None = None
    content: Literal["files", "issues"] = "files"
    root: str | None = Field(default=None, min_length=1, max_length=1024)
    url: str | None = Field(default=None, min_length=1, max_length=1024)
    #: What is at ``url``: a page, an RSS or Atom feed, or SCF's own JSON feed.
    format: Literal["page", "feed", "json_feed"] = "page"
    pm_connection_id: uuid.UUID | None = None
    drive: Drive | None = None
    refresh_minutes: RefreshMinutes | None = None
    name: str | None = Field(default=None, min_length=1, max_length=255)
    freshness_sla_minutes: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _one_target(self) -> Self:
        targets = [
            self.repository_connection_id,
            self.root,
            self.url,
            self.pm_connection_id,
            self.drive,
        ]
        if targets.count(None) != 4:
            raise ValueError(
                "give exactly one of 'repository_connection_id', 'root', 'url', "
                "'pm_connection_id' or 'drive'"
            )
        if self.content == "issues" and self.repository_connection_id is None:
            raise ValueError("issues are read from a 'repository_connection_id'")
        by_id = self.url or self.pm_connection_id or self.drive
        if self.refresh_minutes is not None and not by_id:
            raise ValueError(
                "'refresh_minutes' is for a 'url', a board or a 'drive'; "
                "set it after the first sync"
            )
        return self


@router.post("/sources", response_model=KnowledgeSourceSummary, status_code=status.HTTP_201_CREATED)
def create_source(
    principal: WriterDep,
    request: SourceCreateRequest,
    factory: KnowledgeSessionFactoryDep,
    settings: SettingsDep,
    auth: AuthServiceDep,
) -> KnowledgeSourceSummary:
    """Create a knowledge source (WRITE).

    On a repository connection: it must be an active one in the caller's
    workspace (404 otherwise, never revealing another tenant's); the uri is
    ``<host>/<name>`` and the name defaults to the connection's. One repo source
    per connection (409 on a second).

    With ``content`` ``issues`` it is the connection's GitHub tracker source instead,
    also one per repository: its issues and pull requests, read by the worker through
    the workspace's GitHub connection. Only github.com repositories have one (422).

    On a ``root``, with no repository connection or GitHub App: the checkout
    must resolve inside the workspace's sync directory (403 otherwise, as for
    ``POST /knowledge/sync``) and be a directory (422). The root, relative to
    that directory, is the uri; the name defaults to the directory's. A root
    that is the whole sync directory, or that is, contains or lies inside another
    source's root, is refused (409).

    On a ``url``: a web page, an RSS or Atom feed or a JSON feed, at a public address
    (422 otherwise), once in a workspace (409). Its first sync starts at once.

    On a ``pm_connection_id``: the issues of a connected GitLab or Jira board (422 for
    another kind), once (409), read with the key it was connected with. Everyone in the
    workspace can then find what that key can see, so this one needs ADMIN. Its first sync
    starts at once.

    On a ``drive``: the files of a WebDAV folder, an S3 bucket, a Notion integration or a
    Google Drive folder, once (409; Notion's can't be told apart). The key is kept encrypted
    and never shown again. Needs ADMIN, as a board does. Its first sync starts at once.

    Fill any other with ``POST /knowledge/sync``.
    """
    if request.drive is not None:
        return _create_drive_source(
            principal, request, factory, settings, auth.vault, request.drive
        )
    if request.pm_connection_id is not None:
        return _create_board_source(principal, request, factory, request.pm_connection_id)
    if request.url is not None:
        return _create_web_source(principal, request, factory, request.url)
    if request.root is not None:
        return _create_local_source(principal, request, factory, settings, request.root)
    with factory() as session:
        # Locked, so two requests cannot both find that the connection has no source yet.
        connection = session.get(
            RepositoryConnection, request.repository_connection_id, with_for_update=True
        )
        if (
            connection is None
            or connection.workspace_id != principal.workspace_id
            or not connection.is_active
        ):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="repository connection not found"
            )
        kind, name, config = KnowledgeSourceKind.REPO, connection.name, {}
        uri = f"{connection.host}/{connection.name}"
        same = KnowledgeSource.repository_connection_id == connection.id
        if request.content == "issues":
            kind, name, config = (
                KnowledgeSourceKind.URL,
                f"{connection.name} issues",
                {"tracker": "github"},
            )
            uri = f"https://{uri}"
            same = KnowledgeSource.uri == uri
            try:
                if connection.provider != RepoProvider.GITHUB:  # its host is not always stored
                    raise ValueError("not on GitHub")
                tracker_repo(uri)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="only the issues of a github.com repository can be read",
                ) from exc
        taken = session.scalar(
            select(KnowledgeSource.id).where(
                KnowledgeSource.workspace_id == principal.workspace_id,
                KnowledgeSource.kind == kind,
                same,
            )
        )
        if taken is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"repository connection already has knowledge source {taken}",
            )
        source = KnowledgeSource(
            workspace_id=principal.workspace_id,
            kind=kind,
            name=request.name or name,
            uri=uri,
            repository_connection_id=connection.id,
            freshness_sla_minutes=request.freshness_sla_minutes,
            config=config,
        )
        session.add(source)
        session.commit()
        return _summary(source, datetime.now(UTC))


def _create_local_source(
    principal: Principal,
    request: SourceCreateRequest,
    factory: sessionmaker[Session],
    settings: Settings,
    root: str,
) -> KnowledgeSourceSummary:
    try:
        path = _workspace_root(settings, principal.workspace_id, root)
        if not os.path.isdir(path):
            raise ValueError("root is missing or not a directory")
    except ValueError as exc:  # also a NUL byte in the root, as the sync path does
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    # Stored relative, never as the server path; every sync resolves it again.
    relative = os.path.relpath(path, _workspace_root(settings, principal.workspace_id, ""))
    with factory() as session:
        _refuse_overlapping_root(session, principal.workspace_id, relative)
        source = KnowledgeSource(
            workspace_id=principal.workspace_id,
            kind=KnowledgeSourceKind.REPO,
            name=request.name or os.path.basename(path),
            uri=relative,
            freshness_sla_minutes=request.freshness_sla_minutes,
            config={"root": relative},
        )
        session.add(source)
        session.commit()
        return _summary(source, datetime.now(UTC))


def _create_web_source(
    principal: Principal,
    request: SourceCreateRequest,
    factory: sessionmaker[Session],
    url: str,
) -> KnowledgeSourceSummary:
    url = url.strip().partition("#")[0]
    try:
        parts = urlsplit(url)
        if parts.username is not None or parts.password is not None:
            raise ValueError("an address with a user name or a password in it is not read")
        # Asked again at every request the worker makes: this only answers the person sooner.
        if parts.scheme not in ("http", "https") or not is_public_host(parts.hostname or ""):
            raise ValueError("only a public http:// or https:// address can be read")
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    with factory() as session:
        # The workspace's lock: two requests at once can't both find that there is none yet.
        session.execute(
            select(Workspace.id).where(Workspace.id == principal.workspace_id).with_for_update()
        )
        same = session.scalars(
            select(KnowledgeSource).where(
                KnowledgeSource.workspace_id == principal.workspace_id,
                KnowledgeSource.kind == KnowledgeSourceKind.URL,
                KnowledgeSource.uri == url,
            )
        )
        for source in same:
            if web_format(source) is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"knowledge source {source.id} already reads this address",
                )
        source = KnowledgeSource(
            workspace_id=principal.workspace_id,
            kind=KnowledgeSourceKind.URL,
            # Without the query, which may hold a feed's key: ``uri`` is shown without it too.
            name=request.name or f"{parts.netloc}{parts.path}"[:255],
            uri=url,
            freshness_sla_minutes=request.freshness_sla_minutes,
            refresh_minutes=request.refresh_minutes,
            config={"format": request.format},
        )
        schedule(source, now=datetime.now(UTC))
        session.add(source)
        session.commit()
    return _first_sync(factory, source)


def _first_sync(factory: sessionmaker[Session], source: KnowledgeSource) -> KnowledgeSourceSummary:
    try:
        _sync_connector(factory, source)
    except Exception:  # it is there; the button and the schedule start it later
        logger.warning("could not start the first sync of source %s", source.id, exc_info=True)
    return _summary(source, datetime.now(UTC))


def _create_board_source(
    principal: Principal,
    request: SourceCreateRequest,
    factory: sessionmaker[Session],
    connection_id: uuid.UUID,
) -> KnowledgeSourceSummary:
    try:
        ensure(principal.role, Permission.ADMIN)
    except PermissionDeniedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    with factory() as session:
        # Locked, so two requests cannot both find that the board has no source yet.
        board = session.get(PMConnection, connection_id, with_for_update=True)
        if (
            board is None
            or board.workspace_id != principal.workspace_id
            or board.status == PMConnectionStatus.DISABLED
        ):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="board connection not found"
            )
        tracker = board.provider.value
        if tracker not in BOARD_TRACKERS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="only the issues of a GitLab or a Jira board can be read",
            )
        for other in session.scalars(
            select(KnowledgeSource).where(
                KnowledgeSource.workspace_id == principal.workspace_id,
                KnowledgeSource.kind == KnowledgeSourceKind.URL,
            )
        ):
            if (other.config or {}).get("pm_connection_id") == str(board.id):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"knowledge source {other.id} already reads this board",
                )
        site = (board.external_base_url or "https://gitlab.com").rstrip("/")
        source = KnowledgeSource(
            workspace_id=principal.workspace_id,
            kind=KnowledgeSourceKind.URL,
            name=request.name or f"{board.name} issues"[:255],
            uri=f"{site.removesuffix('/api/v4')}/{board.external_project_key}"[:1024],
            freshness_sla_minutes=request.freshness_sla_minutes,
            refresh_minutes=request.refresh_minutes,
            config={"tracker": tracker, "pm_connection_id": str(board.id)},
        )
        schedule(source, now=datetime.now(UTC))
        session.add(source)
        session.commit()
    return _first_sync(factory, source)


def _allowed_drive(principal: Principal, drive: Drive, settings: Settings) -> None:
    """403 for who may not connect a drive, 422 for an address its key isn't sent to."""
    try:
        ensure(principal.role, Permission.ADMIN)
    except PermissionDeniedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    try:
        check_address(drive.uri, settings)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


def _create_drive_source(
    principal: Principal,
    request: SourceCreateRequest,
    factory: sessionmaker[Session],
    settings: Settings,
    vault: SecretVault,
    drive: Drive,
) -> KnowledgeSourceSummary:
    _allowed_drive(principal, drive, settings)
    with factory() as session:
        # The workspace's lock, as for a web page; the vault adds a key to the workspace in a
        # session of its own, which a full lock would keep waiting.
        session.execute(
            select(Workspace.id)
            .where(Workspace.id == principal.workspace_id)
            .with_for_update(key_share=True)
        )
        same = session.scalars(
            select(KnowledgeSource).where(
                KnowledgeSource.workspace_id == principal.workspace_id,
                KnowledgeSource.kind == KnowledgeSourceKind.URL,
                KnowledgeSource.uri == drive.uri,
            )
        )
        for other in same:
            if drive_kind(other) == drive.connector != "notion":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"knowledge source {other.id} already reads this place",
                )
        source = KnowledgeSource(
            workspace_id=principal.workspace_id,
            kind=KnowledgeSourceKind.URL,
            name=request.name or drive.uri.partition("://")[2][:255],
            uri=drive.uri,
            freshness_sla_minutes=request.freshness_sla_minutes,
            refresh_minutes=request.refresh_minutes,
            config=drive.config(),
        )
        schedule(source, now=datetime.now(UTC))
        keep_key(source, drive, vault)
        try:
            session.add(source)
            session.flush()
            _audit_drive(session, principal, source, "knowledge_source.drive_connected")
            session.commit()
        except Exception:
            forget_key(source, vault)
            raise
    return _first_sync(factory, source)


def _audit_drive(
    session: Session, principal: Principal, source: KnowledgeSource, action: str
) -> None:
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action=action,
            actor_id=principal.user_id,
            target_type="knowledge_source",
            target_id=source.id,
            after={"connector": drive_kind(source), "uri": source.uri},
        )
    )


class DriveCheckRequest(BaseModel):
    """Body for ``POST /knowledge/sources/check``."""

    drive: Drive


class DriveChecked(BaseModel):
    #: The first files that would be read, ten at most.
    names: list[str]


@router.post("/sources/check", response_model=DriveChecked)
def check_drive(
    principal: AdminDep, request: DriveCheckRequest, settings: SettingsDep
) -> DriveChecked:
    """Try the key of a drive and name the first files, without keeping anything (ADMIN).

    422 when the place can't be read, with the reason.
    """
    _allowed_drive(principal, request.drive, settings)
    client = service_client(settings, total_seconds=10.0)
    try:
        return DriveChecked(names=first_names(open_place(request.drive, client)))
    except ValueError as exc:
        refused = getattr(exc, "status", None) in (401, 403)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"access was refused: {exc}" if refused else str(exc),
        ) from exc
    finally:
        client.close()


class DriveKeyRequest(BaseModel):
    """Body for ``PUT /knowledge/sources/{id}/key``: what this kind of drive needs, such as
    ``user`` and ``password``."""

    key: dict[str, SecretStr]


@router.put("/sources/{source_id}/key", status_code=status.HTTP_204_NO_CONTENT)
def change_drive_key(
    principal: AdminDep,
    source_id: str,
    request: DriveKeyRequest,
    factory: KnowledgeSessionFactoryDep,
    auth: AuthServiceDep,
) -> None:
    """Give a drive another key, in the place of the one it has (ADMIN).

    What was read stays. 422 for a source without a key of its own, or a key that doesn't fit.
    """
    found = _assert_source_in_workspace(factory, source_id, principal.workspace_id)
    with factory() as session:
        source = session.get(KnowledgeSource, found.id, with_for_update=True)
        if source is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="knowledge source not found"
            )
        try:
            if drive_kind(source) is None:
                raise ValueError("this source has no key of its own")
            keep_key(source, with_key(source, request.key), auth.vault)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from exc
        _audit_drive(session, principal, source, "knowledge_source.key_changed")
        session.commit()


class SourceUpdateRequest(BaseModel):
    """Body for ``PATCH /knowledge/sources/{id}``."""

    #: How often it is read again; null is only by hand.
    refresh_minutes: RefreshMinutes | None


@router.patch("/sources/{source_id}", response_model=KnowledgeSourceSummary)
def update_source(
    principal: AdminDep,
    source_id: str,
    request: SourceUpdateRequest,
    factory: KnowledgeSessionFactoryDep,
    settings: SettingsDep,
) -> KnowledgeSourceSummary:
    """Choose how often a source of any kind is read again (ADMIN).

    422 for one that can't be read without a person, such as a repository that was never
    synced. The worker looks for the sources that are due every five minutes.
    """
    found = _assert_source_in_workspace(factory, source_id, principal.workspace_id)
    now = datetime.now(UTC)
    with factory() as session:
        source = session.get(KnowledgeSource, found.id, with_for_update=True)
        if source is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="knowledge source not found"
            )
        if request.refresh_minutes is not None:
            try:
                refresh_job(source, settings.knowledge_sync_root)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
                ) from exc
        before = source.refresh_minutes
        source.refresh_minutes = request.refresh_minutes
        # Counted from its last sync, so one that is overdue is read soon.
        schedule(source, now=_utc(source.last_synced_at) or now)
        if source.next_refresh_at is not None:
            source.next_refresh_at = max(source.next_refresh_at, now)
        SqlAuditWriter(session).emit(
            AuditEvent(
                workspace_id=principal.workspace_id,
                action="knowledge_source.refresh_changed",
                actor_id=principal.user_id,
                target_type="knowledge_source",
                target_id=source.id,
                before={"refresh_minutes": before},
                after={"refresh_minutes": source.refresh_minutes},
            )
        )
        session.commit()
        return _summary(source, now)


def _refuse_overlapping_root(session: Session, workspace_id: uuid.UUID, root: str) -> None:
    """409 for a root that is the whole sync directory or overlaps another source's (#673)."""
    if root == os.curdir:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="root is the workspace's whole sync directory; name a checkout inside it",
        )
    for source in session.scalars(
        select(KnowledgeSource).where(KnowledgeSource.workspace_id == workspace_id)
    ):
        other = _local_root(source)
        if other is not None and (_covers(other, root) or _covers(root, other)):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"root overlaps that of knowledge source {source.id} ({other}); "
                    "delete that source or name a checkout outside it"
                ),
            )


def _covers(outer: str, inner: str) -> bool:
    """Whether the relative root ``outer`` is, or contains, ``inner``."""
    return outer in (os.curdir, inner) or inner.startswith(outer + os.sep)


_KINDS = frozenset(k.value for k in KnowledgeSourceKind)


def source_is_id(source: str) -> bool:
    try:
        uuid.UUID(source)
    except ValueError:
        return False
    return True


def workspace_source(session: Session, workspace_id: uuid.UUID, source: str) -> KnowledgeSource:
    """The caller's source by id, name (as ``GET /knowledge/sources`` lists it), uri,
    or a passage label's ``kind:uri``; 404 for a missing *or* foreign one."""
    kind, _, uri = source.partition(":")
    try:
        match = KnowledgeSource.id == uuid.UUID(source)
    except ValueError:
        if kind in {k.value for k in KnowledgeSourceKind} and uri:
            match = and_(
                KnowledgeSource.kind == KnowledgeSourceKind(kind), KnowledgeSource.uri == uri
            )
        else:
            match = KnowledgeSource.uri == source
        match = or_(match, KnowledgeSource.name == source)
    found = session.scalars(
        select(KnowledgeSource)
        .where(KnowledgeSource.workspace_id == workspace_id, match)
        .order_by(KnowledgeSource.id)
        .limit(2)
    ).all()
    if not found and not source_is_id(source):
        # Labels carry the uri as it may leave the server (credentials, query and
        # fragment stripped), so a label's uri is matched in that form too.
        wanted_kind = KnowledgeSourceKind(kind) if kind in _KINDS and uri else None
        wanted = strip_uri_credentials(uri if wanted_kind else source)
        candidates = session.scalars(
            select(KnowledgeSource)
            .where(KnowledgeSource.workspace_id == workspace_id)
            .order_by(KnowledgeSource.id)
        )
        found = [
            s
            for s in candidates
            if strip_uri_credentials(s.uri) == wanted
            and (wanted_kind is None or s.kind == wanted_kind)
        ][:2]
    if not found:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="knowledge source not found"
        )
    if len(found) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="several knowledge sources match this name or uri; pass the source id",
        )
    return found[0]


@router.get("/settings/history", response_model=HistorySettings)
def get_history_settings(principal: ReaderDep, session: DbSession) -> HistorySettings:
    """How many days documents that changed or went can be searched back (READ)."""
    workspace = session.get_one(Workspace, principal.workspace_id)
    return HistorySettings.model_validate((workspace.settings or {}).get(HISTORY_SETTING) or {})


@router.put("/settings/history", response_model=HistorySettings)
def put_history_settings(
    principal: AdminDep, session: DbSession, body: HistorySettings
) -> HistorySettings:
    """Set it (admin, audited). What is older is deleted the next night, for good."""
    workspace = session.get_one(Workspace, principal.workspace_id, with_for_update=True)
    before = (workspace.settings or {}).get(HISTORY_SETTING)
    workspace.settings = {**(workspace.settings or {}), HISTORY_SETTING: body.model_dump()}
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action="knowledge.history_settings_updated",
            actor_id=principal.user_id,
            target_type="workspace",
            target_id=workspace.id,
            before=before,
            after=body.model_dump(),
        )
    )
    session.commit()
    return body


@router.get("/document", response_model=KnowledgeDocumentResponse)
def document(
    principal: ReaderDep,
    session: DbSession,
    source: Annotated[str, Query(min_length=1, description="Knowledge source id, name or uri")],
    path: Annotated[str, Query(min_length=1, description="Document path in that source")],
    max_tokens: Annotated[int, Query(ge=1, le=MAX_DOCUMENT_TOKENS)] = 8_000,
    at: Annotated[Moment | None, Query(description="The document as it was at this moment")] = None,
    cursor: Annotated[
        str | None, Query(max_length=64, description="next_cursor of the part before")
    ] = None,
) -> KnowledgeDocumentResponse:
    """A whole document's chunks in order, capped at ``max_tokens`` (READ).

    ``cursor`` reads on where the part before ended, so the parts together are the
    document. It is refused (409) once the document has been indexed again with other
    text: read it from the start then.

    Whole chunks only, never a cut one; each passage costs its serialized
    size, metadata included, and ``truncated`` says the rest was left out.
    Symbol summaries are index entries, not document text, so they are
    skipped. Workspace-scoped: another workspace's source is not found. With
    ``at``, the document as SCF had it at that moment (#781).
    """
    found = workspace_source(session, principal.workspace_id, source)
    if principal.agent:
        refuse_workspace_document(session, found.id)
    rows: list[RetrievalChunk | RetrievalChunkPast] = []
    for of in passage_tables(at):
        rows += session.scalars(
            select(of)
            .join(KnowledgeSource, KnowledgeSource.id == of.knowledge_source_id)
            .where(
                of.knowledge_source_id == found.id,
                of.workspace_id == principal.workspace_id,
                of.path == path,
                of.chunk_type != ChunkType.SUMMARY,
                still_shared(of),
                *there_at(of, at),
            )
            .order_by(of.start_line.asc().nulls_last(), of.end_line, of.content_hash)
        )
    if at is not None:
        rows.sort(key=lambda r: (r.start_line is None, r.start_line, r.end_line, r.content_hash))
    if not rows:
        detail = "document not found"
        scope = KnowledgeScope(workspace_id=principal.workspace_id, at=at)
        for start in history_starts(session, scope):
            if start.source_id == str(found.id):
                detail = f"history for this source starts on {start.starts_at:%Y-%m-%d %H:%M} UTC"
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)
    version = hashlib.sha256("".join(row.content_hash for row in rows).encode()).hexdigest()[:16]
    first = _document_position(cursor, version) if cursor is not None else 0
    uri = strip_uri_credentials(found.uri)
    passages: list[KnowledgePassage] = []
    tokens = 0
    for row in rows[first:]:
        passage = KnowledgePassage(
            id=str(row.id),
            content=row.content,
            chunk_type=ContractChunkType(row.chunk_type.value),
            path=row.path,
            start_line=row.start_line,
            end_line=row.end_line,
            weight=row.weight,
            source_id=str(found.id),
            source_uri=uri,
            metadata={**(row.chunk_metadata or {}), "source_kind": found.kind.value},
            source=source_label(found.kind.value, uri, row.path),
        )
        # The whole serialized passage counts, metadata and labels too (#671).
        cost = count_tokens(passage.model_dump_json())
        if tokens + cost > max_tokens:
            break
        tokens += cost
        passages.append(passage)
    end = first + len(passages)
    return KnowledgeDocumentResponse(
        source_id=str(found.id),
        source=uri,
        path=path,
        passages=passages,
        tokens=tokens,
        total_chunks=len(rows),
        truncated=end < len(rows),
        next_cursor=f"{end}.{version}" if end < len(rows) else None,
    )


def _document_position(cursor: str, version: str) -> int:
    """The chunk a ``next_cursor`` (``<chunk>.<version of the document>``) starts at."""
    position, _, of = cursor.partition(".")
    if not (position.isascii() and position.isdigit() and of):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="not a document cursor"
        )
    if of != version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="the document changed since this cursor was given; read it from the start",
        )
    return int(position)
