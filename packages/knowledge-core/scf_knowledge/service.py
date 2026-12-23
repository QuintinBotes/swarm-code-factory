"""The Knowledge service: end-to-end hybrid search (plan Task 1.3, RAG spine).

:class:`KnowledgeService` is the public face of the retrieval pipeline and the
proof that the spine works end-to-end. It structurally satisfies the frozen
:class:`scf_contracts.protocols.KnowledgeStore` Protocol (``index`` + ``search``)
and orchestrates, per the spec's *Knowledge and Retrieval Architecture* diagram::

    query
      ├─ semantic search (pgvector, cosine)  → top-N
      ├─ keyword search   (Postgres BM25)    → top-N
      │            │
      │            ▼
      │   RRF fusion (k = 60)
      │            │
      │            ▼
      │   cross-encoder rerank (+ chunk-type weight boost)
      │            │
      │            ▼
      └─ attributed top-k  (source_id / source_uri carried through)

``index`` delegates to the pgvector store, which persists the rows both legs read
(on Postgres it also populates the ``tsvector`` the BM25 leg ranks over), so a
single index call feeds the whole hybrid pipeline.

With no embedder configured the service runs **BM25-only** and says so
(ADR-0018): :attr:`legs` is ``["bm25"]`` and :attr:`vector_leg` is
``"unconfigured"``; indexing stores chunks without embeddings. It never
substitutes a fake semantic leg. Likewise an unconfigured reranker is
reported as :attr:`rerank_status` ``"off"`` (weighted-RRF order).
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass

from scf_contracts.dtos import Chunk, IndexResult, KnowledgeScope, Ranked, RetrievedChunk
from scf_contracts.protocols import EmbeddingClient, RerankerClient
from scf_knowledge.history import HistoryStart, history_starts
from scf_knowledge.removed import RemovalKey
from scf_knowledge.retriever import HybridRetriever
from scf_knowledge.stores import Bm25Store, PgVectorStore, SessionFactory
from scf_obs.metrics import get_metrics

__all__ = ["KnowledgeService", "asks_about_tests", "is_test_path"]

#: How many results each leg (semantic / keyword) contributes before fusion
#: (spec pipeline: "top-50" per leg).
DEFAULT_CANDIDATE_K: int = 50

#: The same for a page past those (#753): what one keyword search scores
#: (``stores._BM25_CANDIDATE_LIMIT``).
#: shortcut: results end after this many hits per leg; raise both to page deeper.
DEEP_CANDIDATE_K: int = 200

#: How many fused candidates are sent to the (more expensive) reranker.
DEFAULT_RERANK_CANDIDATES: int = 50

#: Most passages one file sends to the reranker (#525): one large file must not
#: fill every candidate slot. The results then keep one passage per file and list
#: the file's other hits under ``metadata["related"]`` (#676).
MAX_RESULTS_PER_FILE: int = 2

#: Most other hits of a file one result lists under ``metadata["related"]``.
MAX_RELATED: int = 5

#: Weight factor of a test file's passages when the query does not ask about
#: tests (#676): tests and mocks repeat a symbol's name more than its source does.
TEST_PATH_WEIGHT: float = 0.5

#: Directory names that hold tests, compared lower-cased; so does any ending in
#: ``tests`` or ``.test`` (``UnitTests``, ``App.Tests``, ``App.Test``).
_TEST_DIRS = frozenset(
    {"test", "testing", "__tests__", "__mocks__", "mocks", "fixtures", "e2e", "testdata"}
)
_TEST_FILE_RE = re.compile(
    r"^(?:test_|conftest\.py$)|_test\.\w+$|\.(?:test|spec|mock)s?\.\w+$"
    r"|[a-z0-9](?:Tests?|Mocks?)\.\w+$|^(?:Test|Mock)[A-Z]\w*\.\w+$"
)
#: Query words that ask about tests, after splitting identifiers into words.
_TEST_WORDS = frozenset(
    {"test", "tests", "testing", "tested", "mock", "mocks", "fixture", "fixtures"}
)


def is_test_path(path: str | None) -> bool:
    """Whether ``path`` names a test, mock or fixture file (#676)."""
    if not path:
        return False
    *dirs, name = path.replace("\\", "/").split("/")
    return bool(_TEST_FILE_RE.search(name)) or any(
        d.lower() in _TEST_DIRS or d.lower().endswith(("tests", ".test")) for d in dirs
    )


def asks_about_tests(query: str) -> bool:
    """Whether ``query`` mentions tests (``test_retry``, ``RetryTests``, "mocks")."""
    return any(w.lower() in _TEST_WORDS for w in re.findall(r"[A-Za-z][a-z]*", query))


#: Default per-call reranker latency budget (ms) — matches
#: :data:`scf_knowledge.reranker.DEFAULT_RERANK_TIMEOUT_MS`.
DEFAULT_RERANK_BUDGET_MS: int = 800


@dataclass(frozen=True)
class SearchPage:
    """One page of search results."""

    results: list[RetrievedChunk]
    #: There may be results after these.
    more: bool
    #: A configured reranker gave no scores, so the order is the fused one.
    rerank_fell_back: bool


class KnowledgeService:
    """Hybrid retrieval service. Implements ``KnowledgeStore``."""

    def __init__(
        self,
        retriever: HybridRetriever,
        *,
        vector_store: PgVectorStore | None = None,
        vector_configured: bool | None = None,
        candidate_k: int = DEFAULT_CANDIDATE_K,
        rerank_candidates: int = DEFAULT_RERANK_CANDIDATES,
        rerank_enabled: bool = True,
        rerank_budget_ms: int = DEFAULT_RERANK_BUDGET_MS,
    ) -> None:
        self._retriever = retriever
        self._vector_store = vector_store
        if vector_configured is None:
            vector_configured = (
                vector_store.has_embedder
                if vector_store is not None
                else retriever.vector_configured
            )
        self._vector_configured = vector_configured
        self._candidate_k = candidate_k
        self._rerank_candidates = rerank_candidates
        self._rerank_enabled = rerank_enabled
        self._rerank_budget_ms = rerank_budget_ms

    @classmethod
    def from_session_factory(
        cls,
        session_factory: SessionFactory,
        embedding_client: EmbeddingClient | None,
        reranker: RerankerClient | None,
        *,
        candidate_k: int = DEFAULT_CANDIDATE_K,
        rerank_candidates: int = DEFAULT_RERANK_CANDIDATES,
        rerank_enabled: bool = True,
        rerank_budget_ms: int = DEFAULT_RERANK_BUDGET_MS,
        search_timeout_ms: int | None = None,
        removal_key: RemovalKey | None = None,
    ) -> KnowledgeService:
        """Build a service from a DB session factory and BYOK clients.

        ``embedding_client=None`` selects honest BM25-only mode (ADR-0018);
        ``reranker=None`` selects rerank-off (weighted-RRF order).
        ``search_timeout_ms`` bounds each leg's queries on Postgres; past it a
        search raises :class:`~scf_knowledge.stores.SearchTimeoutError`. ``removal_key``
        lets indexing recognise what was removed for good (#759).
        """
        vector_store = PgVectorStore(
            session_factory,
            embedding_client,
            search_timeout_ms=search_timeout_ms,
            removal_key=removal_key,
        )
        keyword_store = Bm25Store(session_factory, search_timeout_ms=search_timeout_ms)
        retriever = HybridRetriever(
            vector_store if embedding_client is not None else None,
            keyword_store,
            reranker,
            rerank_enabled=rerank_enabled,
        )
        return cls(
            retriever,
            vector_store=vector_store,
            vector_configured=embedding_client is not None,
            candidate_k=candidate_k,
            rerank_candidates=rerank_candidates,
            rerank_enabled=rerank_enabled,
            rerank_budget_ms=rerank_budget_ms,
        )

    @property
    def last_rerank(self) -> object | None:
        """Server-side telemetry for the most recent ``search`` rerank step.

        A :class:`scf_knowledge.retriever.RerankDebug` (provider, latency,
        ``fallback_used``, rank delta) — redacted, for the debug payload and the
        observability "reranker delta" metric.
        """
        return self._retriever.last_rerank

    @property
    def retriever(self) -> HybridRetriever:
        """The underlying hybrid retriever (used by the eval ablation to score a
        single leg — ``semantic`` / ``keyword`` — against the full pipeline)."""
        return self._retriever

    @property
    def vector_configured(self) -> bool:
        """Whether a real embedder backs the vector leg (ADR-0018)."""
        return self._vector_configured

    @property
    def legs(self) -> list[str]:
        """Retrieval legs a search runs: ``["bm25"]`` or ``["bm25", "vector"]``."""
        return ["bm25", "vector"] if self._vector_configured else ["bm25"]

    @property
    def vector_leg(self) -> str:
        """Vector-leg state for search responses: configured | unconfigured."""
        return "configured" if self._vector_configured else "unconfigured"

    @property
    def rerank_status(self) -> str:
        """Rerank state for search responses: ``"off"`` or the provider name."""
        return self._retriever.rerank_status

    def index(
        self, source_id: str, chunks: list[Chunk], *, defer_embedding: bool = False
    ) -> IndexResult:
        """Embed and persist ``chunks`` for ``source_id`` (idempotent by hash)."""
        return self._require_store().index(source_id, chunks, defer_embedding=defer_embedding)

    def embed_missing(self, source_id: str) -> tuple[int, list[str]]:
        """Embed rows indexed before an embedder was configured (see the store)."""
        return self._require_store().embed_missing(source_id)

    def refresh_counts(self, source_id: str) -> None:
        """Store ``source_id``'s chunk and file counts on its row (see the store)."""
        self._require_store().refresh_counts(source_id)

    def redactor(self, source_id: str) -> Callable[[str], str]:
        """What masks text before it is stored for ``source_id`` (see the store)."""
        return self._require_store().redactor(source_id)

    # -- sync surface (Task 1.4): makes the service a ``sync.SyncStore``) ---- #

    def source_paths(self, source_id: str) -> set[str]:
        """Distinct file paths currently indexed for ``source_id``."""
        return self._require_store().source_paths(source_id)

    def files_read(self, source_id: str) -> dict[str, str]:
        """What the file reader has read, and from which bytes (see the store)."""
        return self._require_store().files_read(source_id)

    def scan_pages(self, source_id: str) -> tuple[int, int] | None:
        """How many pages of scans may be read, today still and in a day (see the store)."""
        return self._require_store().scan_pages(source_id)

    def scans_used(self, source_id: str, pages: int) -> None:
        """Count ``pages`` of scans that were read (see the store)."""
        self._require_store().scans_used(source_id, pages)

    def files_refused(self, source_id: str) -> dict[str, tuple[str, str | None, int]]:
        """What the file reader did not read, and why (see the store)."""
        return self._require_store().files_refused(source_id)

    def keep_refused(
        self, source_id: str, refused: Mapping[str, tuple[str, str | None, int]]
    ) -> None:
        """Store what :meth:`files_refused` gives (see the store)."""
        self._require_store().keep_refused(source_id, refused)

    def delete_source_paths(self, source_id: str, paths: Iterable[str]) -> int:
        """Delete every indexed chunk of ``source_id`` whose path is in ``paths``."""
        return self._require_store().delete_source_paths(source_id, paths)

    def forget_past(self, source_id: str, gone: Callable[[str], bool]) -> None:
        """Delete the past passages at the paths that ``gone`` names (see the store)."""
        self._require_store().forget_past(source_id, gone)

    def documents_gone(self, source_id: str, paths: Iterable[str]) -> None:
        """Note that a source no longer has the documents at ``paths`` (see the store)."""
        self._require_store().documents_gone(source_id, paths)

    def delete_stale(self, source_id: str, current: Mapping[str, Collection[str]]) -> int:
        """Delete chunks at ``current``'s paths whose hash is no longer listed there."""
        return self._require_store().delete_stale(source_id, current)

    def delete_source(
        self, source_id: str, *, progress: Callable[[int], None] | None = None
    ) -> int:
        """Delete ``source_id``, its chunks and its sync history (see the store)."""
        return self._require_store().delete_source(source_id, progress=progress)

    @property
    def session_factory(self) -> SessionFactory:
        """The session factory behind this service's store (sync reads a source's row)."""
        return self._require_store()._session_factory

    def _require_store(self) -> PgVectorStore:
        if self._vector_store is None:
            raise RuntimeError(
                "KnowledgeService has no vector store; build it with "
                "KnowledgeService.from_session_factory to enable indexing/sync."
            )
        return self._vector_store

    def history_starts(self, scope: KnowledgeScope) -> list[HistoryStart]:
        """The sources that say nothing about ``scope.at``: their history begins later (#781)."""
        with self.session_factory() as session:
            return history_starts(session, scope)

    def search(self, query: str, scope: KnowledgeScope, k: int = 10) -> list[RetrievedChunk]:
        """Hybrid search: semantic + keyword -> RRF -> rerank -> attributed top-k.

        In BM25-only mode (no embedder) only the keyword leg runs; callers
        surface that via :attr:`legs` / :attr:`vector_leg` (ADR-0018). With ``scope.at``
        it searches what the documents said at that moment (#781).
        """
        return self.search_page(query, scope, k).results

    def search_page(
        self, query: str, scope: KnowledgeScope, k: int = 10, offset: int = 0
    ) -> SearchPage:
        """The ``k`` results after the first ``offset``, one per file (#676, #753).

        Every page cuts the same list, so over an unchanged index no file is on two
        pages: first the files of the usual candidates, reranked, then those only found
        with :data:`DEEP_CANDIDATE_K` hits per leg, in fused order. The second list is
        read only by a page that needs it, so a first page costs what it always did.
        """
        began = time.perf_counter()
        stages: dict[str, float] = {}
        ranked, by_file, full = self._candidates(query, scope, self._candidate_k, stages)
        reranked = _timed(
            stages,
            "rerank",
            self._retriever.rerank,
            query,
            ranked[: self._rerank_candidates],
            self._rerank_candidates,
        )
        # shortcut: a search at the same moment may have replaced it; return it from
        # rerank() once more than a metric needs it.
        rerank = self._retriever.last_rerank
        results = _one_per_file(reranked, by_file)
        end = offset + k
        if full and offset and len(results) <= end:
            deep, deep_by_file, _ = self._candidates(query, scope, DEEP_CANDIDATE_K, stages)
            seen = {_file_key(chunk, chunk.id) for chunk in results}
            rest = [
                item.chunk.model_copy(update={"score": item.score}) for item in deep if item.chunk
            ]
            results += [
                chunk
                for chunk in _one_per_file(rest, deep_by_file)
                if _file_key(chunk, chunk.id) not in seen
            ]
            full = False
        get_metrics().record_retrieval(
            hit=bool(results),
            total_latency_seconds=time.perf_counter() - began,
            stage_latencies=stages,
            reranker_delta=(
                rerank.rank_delta_mean if rerank is not None and not rerank.fallback_used else None
            ),
        )
        return SearchPage(
            results=results[offset:end],
            more=len(results) > end or full,
            rerank_fell_back=bool(reranked) and all(c.rerank_score is None for c in reranked),
        )

    def _candidates(
        self, query: str, scope: KnowledgeScope, per_leg: int, stages: dict[str, float]
    ) -> tuple[list[Ranked], dict[object, list[Ranked]], bool]:
        """Fused hits, at most :data:`MAX_RESULTS_PER_FILE` a file; all hits by file; and
        whether a leg gave all it was asked for, so that there may be more."""
        legs = self._retriever
        rankings = [_timed(stages, "keyword", legs.keyword, query, scope, per_leg)]
        if self._vector_configured:
            # Semantic first: RRF ties break by leg order, and the eval
            # "fused" ablation (corpus_eval) fuses [semantic, keyword].
            rankings.insert(0, _timed(stages, "semantic", legs.semantic, query, scope, per_leg))
        fused = _timed(stages, "fusion", legs.fuse, rankings)
        if not asks_about_tests(query):
            fused = _demote_tests(fused)
        by_file: dict[object, list[Ranked]] = {}
        diverse = []
        for item in fused:
            hits = by_file.setdefault(_file_key(item.chunk, item.chunk_id), [])
            hits.append(item)
            if len(hits) <= MAX_RESULTS_PER_FILE:
                diverse.append(item)
        return diverse, by_file, any(len(ranking) >= per_leg for ranking in rankings)


def _one_per_file(
    chunks: Iterable[RetrievedChunk], by_file: Mapping[object, list[Ranked]]
) -> list[RetrievedChunk]:
    """The first of ``chunks`` for each file, its other hits under ``related`` (#676)."""
    best: dict[object, RetrievedChunk] = {}
    for chunk in chunks:
        key = _file_key(chunk, chunk.id)
        if key in best:
            continue
        related = [
            {"id": h.chunk.id, "start_line": h.chunk.start_line, "end_line": h.chunk.end_line}
            for h in by_file[key]
            if h.chunk is not None and h.chunk.id != chunk.id
        ][:MAX_RELATED]
        if related:
            chunk = chunk.model_copy(update={"metadata": {**chunk.metadata, "related": related}})
        best[key] = chunk
    return list(best.values())


def _timed[**P, T](
    stages: dict[str, float],
    stage: str,
    call: Callable[P, T],
    *args: P.args,
    **kwargs: P.kwargs,
) -> T:
    """``call``'s result, its seconds added to ``stage``'s."""
    began = time.perf_counter()
    result = call(*args, **kwargs)
    stages[stage] = stages.get(stage, 0.0) + time.perf_counter() - began
    return result


def _file_key(chunk: RetrievedChunk | None, chunk_id: object) -> object:
    """A passage's file; a chunk without a path is its own "file"."""
    return (chunk.source_id, chunk.path) if chunk and chunk.path else chunk_id


def _demote_tests(fused: list[Ranked]) -> list[Ranked]:
    """``fused`` with test files' scores and weights at :data:`TEST_PATH_WEIGHT` (#676).

    The weight carries the factor through the rerank (relevance x weight) and
    its weighted-RRF fallback; the score reorders the candidates before it.
    """
    scored: list[tuple[float, Ranked]] = []
    for item in fused:
        chunk = item.chunk
        if chunk is not None and is_test_path(chunk.path):
            weight = (chunk.weight or 1.0) * TEST_PATH_WEIGHT
            item = item.model_copy(update={"chunk": chunk.model_copy(update={"weight": weight})})
            scored.append((item.score * TEST_PATH_WEIGHT, item))
        else:
            scored.append((item.score, item))
    return [item for _, item in sorted(scored, key=lambda pair: pair[0], reverse=True)]
