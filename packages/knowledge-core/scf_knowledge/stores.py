"""Indexed retrieval stores for the SCF Knowledge/RAG pipeline (Task 1.2, spine).

Two stores sit on top of the ``scf_db`` :class:`~scf_db.models.RetrievalChunk`
table and form the two legs of hybrid retrieval (the RRF fusion + reranking that
combines them lands in Task 1.3):

* :class:`PgVectorStore` — the *semantic* leg. ``index`` embeds chunk content via
  an injected :class:`~scf_contracts.protocols.EmbeddingClient` and writes
  ``RetrievalChunk`` rows; ``search`` ranks by cosine similarity. On Postgres it
  uses pgvector's ``cosine_distance`` operator (index-friendly, runs in the DB);
  on SQLite it computes cosine in Python over the JSON-degraded ``embedding``
  column so the same store is unit-testable without a live Postgres. Indexing is
  idempotent by ``content_hash`` — the foundation incremental sync builds on
  (Task 1.4). It structurally satisfies the frozen ``KnowledgeStore`` Protocol.

* :class:`Bm25Store` — the *lexical* leg. ``search`` ranks by exact Okapi BM25
  on **both** dialects (spec J §2.5, ADR-0017): on Postgres an OR ``tsquery``
  (``'simple'`` config over the shared tokeniser's output, never raw content —
  so dotted/code lexemes match the rescorer exactly) picks up to 200
  candidates by the summed IDF of the query terms each holds, then
  ``ts_rank_cd`` (candidate-then-rescore), and the
  shared pure :func:`bm25_score` rescores them with corpus statistics that
  indexing maintains incrementally (``retrieval_term_stats``,
  ``retrieval_chunk.token_count``, ``retrieval_workspace_stats``); on SQLite
  every in-scope chunk is a candidate, scored by the same function with the
  same statistics — so both dialects rank identically on the same corpus. This
  recovers exact-identifier matches (e.g. a rare symbol) that a dense embedding
  dilutes — the documented reason SCF retrieval is always hybrid.

Both stores are dialect-aware so the identical call sites work against the SQLite
unit-test backend and the Postgres production/CI backend. The vector store's
embedding client is optional (ADR-0018): with no embedder configured, indexing
stores chunks without embeddings, vector ``search`` refuses with
:class:`VectorLegUnconfiguredError`, and callers run the BM25 leg alone — and
say so — instead of silently faking semantic relevance.
"""

from __future__ import annotations

import hashlib
import math
import re
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import numpy as np
from sqlalchemy import (
    Boolean,
    ColumnElement,
    Float,
    Select,
    and_,
    bindparam,
    case,
    delete,
    func,
    not_,
    or_,
    select,
    text,
    update,
)
from sqlalchemy import cast as cast_
from sqlalchemy.dialects.postgresql import TSQUERY, TSVECTOR
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.sql.functions import GenericFunction

if TYPE_CHECKING:
    from sqlalchemy import Table

from scf_contracts.dtos import Chunk, IndexResult, KnowledgeScope, RetrievedChunk
from scf_contracts.enums import ChunkType
from scf_contracts.protocols import EmbeddingClient
from scf_db.models import (
    KnowledgeSource,
    RetrievalChunk,
    RetrievalChunkPast,
    RetrievalTermStat,
    RetrievalWorkspaceStat,
)
from scf_db.models.enums import ChunkType as DbChunkType
from scf_db.models.enums import KnowledgeSourceKind
from scf_db.models.world import SYNC_ACTOR, WorldDocument
from scf_knowledge.allowance import scan_pages, scans_used
from scf_knowledge.fusion import DEFINES_QUERY_IDENTIFIER
from scf_knowledge.interrupts import INTERRUPTS
from scf_knowledge.redaction import redact_secrets
from scf_knowledge.removed import (
    RemovalKey,
    Removals,
    mask_passages,
    names_lock,
    redacted_chunks,
    title_of,
)
from scf_knowledge.text import (
    cap_query_terms,
    chunk_tokens,
    identifier_terms,
    is_instruction_path,
    strip_uri_credentials,
    tsquery_literal,
    tsvector_literal,
)
from scf_knowledge.text import query_terms as _query_terms_of

__all__ = [
    "HISTORY_FROM",
    "Bm25Store",
    "KnowledgeSourceNotFoundError",
    "Passage",
    "PgVectorStore",
    "SearchTimeoutError",
    "VectorLegUnconfiguredError",
    "bm25_score",
    "in_document",
    "passage_tables",
    "rebuild_bm25_stats",
    "source_filter",
    "still_shared",
    "there_at",
    "workspace_wide",
]

# A session factory: anything callable that returns a new ``Session`` (e.g. a
# SQLAlchemy ``sessionmaker``). Matches ``scf_db.create_session_factory``.
SessionFactory = Callable[[], Session]

#: A passage: one in the index, or one that left it.
Passage = RetrievalChunk | RetrievalChunkPast

_NO_DOCUMENT = (DbChunkType.CODE, DbChunkType.SUMMARY)

#: The passages that history keeps (#781): documents. Git has the past of code and commits.
_KEPT_AS_PAST = (
    RetrievalChunk.chunk_type.not_in(_NO_DOCUMENT),
    or_(RetrievalChunk.path.is_(None), RetrievalChunk.path.not_like("commits/%")),
)

# Okapi BM25 free parameters. ``b`` is below the textbook 0.75 because code
# chunks are whole AST units, never split, so lengths run from a few tokens to
# over a thousand; at 0.75 a long class or function body loses to any short
# chunk that mentions the same words (#267: recall@5 on the real-corpus eval
# rises at b = 0.3-0.5 and falls back above 0.6).
_BM25_K1 = 1.5
_BM25_B = 0.5

#: Postgres candidate-pool size for BM25 candidate-then-rescore (spec J §2.5).
_BM25_CANDIDATE_LIMIT = 200

#: Page size for ``IN`` lists and bulk cleanups. SQLite caps bound variables
#: at 32,766 and Postgres at 65,535 per statement, so every term/path list
#: that can grow with corpus size is paged well below both.
_IN_PAGE = 5_000

#: Texts per ``embed`` call, for new chunks and the NULL-embedding backlog
#: alike (``HttpEmbeddingClient`` sends one POST per call; OpenAI accepts at
#: most 2,048 inputs per request).
_EMBED_BATCH = 256

#: Keyset page size for :func:`rebuild_bm25_stats`.
_REBUILD_PAGE = 2_000

#: Term statistics :func:`rebuild_bm25_stats` corrects per transaction.
_TERM_INSERT_BATCH = 10_000

#: ``retrieval_term_stats.term`` column width; longer terms are not tracked.
_TERM_MAX_LEN = 255

#: Tokens from :func:`~scf_knowledge.text.tokenize` hold no quote or backslash, so
#: they are safe inside a quoted tsvector/tsquery lexeme. Asserted at query time.
_SAFE_LEXEME_RE = re.compile(r"[^'\\]+")


def _pages(items: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    """Yield ``items`` in slices of at most ``size`` (IN-list paging)."""
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _dialect_insert(session: Session, model: Any) -> Any:
    """The dialect ``insert`` for ``model`` (for ``on_conflict_do_update``)."""
    if session.get_bind().dialect.name == "postgresql":
        return pg_insert(model)
    return sqlite_insert(model)


class KnowledgeSourceNotFoundError(LookupError):
    """Raised when ``index`` targets a ``source_id`` that has no row."""


class SearchTimeoutError(RuntimeError):
    """A search ran past its Postgres statement timeout (``SET LOCAL statement_timeout``)."""


#: SQLSTATE ``query_canceled``: Postgres cancelled the statement (its timeout ran out).
_QUERY_CANCELED = "57014"


@contextmanager
def _search_session(factory: SessionFactory, timeout_ms: int | None) -> Iterator[Session]:
    """A session whose statements Postgres cancels after ``timeout_ms`` (unset or 0: none).

    ``SET LOCAL`` lasts for the session's one transaction, so a pooled connection
    goes back without the limit. A cancelled statement raises
    :class:`SearchTimeoutError`.
    """
    with factory() as session:
        if timeout_ms and session.get_bind().dialect.name == "postgresql":
            # set_config(..., true) is SET LOCAL with a bound value.
            session.execute(
                text("SELECT set_config('statement_timeout', :ms, true)"),
                {"ms": str(int(timeout_ms))},
            )
        try:
            yield session
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) == _QUERY_CANCELED:
                raise SearchTimeoutError(
                    f"knowledge search took longer than {timeout_ms} ms; use a shorter query"
                ) from exc
            raise


class VectorLegUnconfiguredError(RuntimeError):
    """Raised when vector search is attempted with no embedder configured.

    Fail-closed (ADR-0007/0018): an unconfigured vector leg refuses loudly
    instead of returning keyword (or empty) results dressed as semantic ones.
    Callers that can degrade honestly — ``KnowledgeService`` in BM25-only mode
    — never call the vector leg; callers that strictly need vectors (an API
    route with ``require_vector``) map this to HTTP 503.
    """


def bm25_score(
    query_terms: Iterable[str],
    doc_terms: Sequence[str],
    df: Mapping[str, int],
    n_docs: int,
    avg_len: float,
    *,
    symbol: str | None = None,
    k1: float = _BM25_K1,
    b: float = _BM25_B,
) -> float:
    """Exact Okapi BM25 score of one document for ``query_terms`` (pure).

    The single scorer shared by both dialects (spec J §2.5): ``df`` maps a term
    to its corpus document frequency, ``n_docs`` is the corpus size and
    ``avg_len`` its mean token length. Repeated query terms count once. Uses
    the non-negative IDF form ``log(1 + (N - df + 0.5) / (df + 0.5))``.

    ``symbol`` is the token of the symbol the document defines (a code chunk's
    class or function name). A query term equal to it adds ``idf * (k1 + 1)``,
    the ceiling a term's body contribution saturates below, so the chunk that
    defines a symbol outranks every chunk that only uses it, however long the
    definition is (#267).
    """
    if n_docs <= 0 or not doc_terms:
        return 0.0
    doc_len = len(doc_terms)
    mean_len = avg_len if avg_len > 0.0 else 1.0
    term_freq = Counter(doc_terms)
    score = 0.0
    for term in set(query_terms):
        freq = term_freq.get(term, 0)
        if freq == 0:
            continue
        idf = _idf(df.get(term, 0), n_docs)
        denom = freq + k1 * (1 - b + b * doc_len / mean_len)
        score += idf * (freq * (k1 + 1)) / denom
        if term == symbol:
            score += idf * (k1 + 1)
    return score


def _idf(doc_freq: int, n_docs: int) -> float:
    """BM25's non-negative IDF, ``log(1 + (N - df + 0.5) / (df + 0.5))``."""
    return math.log(1 + (n_docs - doc_freq + 0.5) / (doc_freq + 0.5))


def _rarest_first(
    idf: Mapping[str, float], df: Mapping[str, int]
) -> Iterator[tuple[list[str], float]]:
    """Growing sets of the rarest terms of ``idf``, and the summed IDF of the rest.

    The first set can fill the candidate pool, each next one matches about four
    times as many chunks, and the last holds every term.
    """
    terms = sorted(idf, key=lambda term: (-idf[term], term))
    matches, wanted = 0, _BM25_CANDIDATE_LIMIT
    for count, term in enumerate(terms, start=1):
        matches += df.get(term, 0)
        if matches >= wanted or count == len(terms):
            yield terms[:count], sum(idf[left] for left in terms[count:])
            wanted = 4 * matches


def _defined_symbol(row: Passage, identifiers: frozenset[str]) -> str | None:
    """The query identifier ``row`` defines (its class or function name), if any."""
    symbol = (row.chunk_metadata or {}).get("symbol")
    term = symbol.lower() if isinstance(symbol, str) else None
    return term if term in identifiers else None


def _defines_identifier(row: Passage, identifiers: frozenset[str]) -> bool:
    """Whether ``row`` defines a query identifier, or is the file named by one."""
    stem = (row.path or "").replace("\\", "/").rsplit("/", 1)[-1].split(".", 1)[0].lower()
    return _defined_symbol(row, identifiers) is not None or (bool(stem) and stem in identifiers)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _path_patterns(glob: str) -> list[str]:
    """``KnowledgeScope.path_globs`` entry ``glob`` as LIKE patterns (escaped with a backslash)."""
    literal = re.sub(r"([\\%_])", r"\\\1", glob.strip().removeprefix("./"))
    if "*" in glob or "?" in glob:
        return [literal.replace("*", "%").replace("?", "_")]
    return [literal.rstrip("/"), f"{literal.rstrip('/')}/%"]


def _as_utc(moment: datetime) -> datetime:
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def _scope_filter(
    stmt: Select, scope: KnowledgeScope | None, of: type[Passage] = RetrievalChunk
) -> Select:
    """Apply ``KnowledgeScope`` predicates (workspace, source, path, dates, repos).

    The statement must already select from / join ``of``; this joins
    ``KnowledgeSource`` for source-level predicates. What an MCP connection does not share
    now is left out for every scope, and for none.
    """
    stmt = stmt.join(KnowledgeSource, of.knowledge_source_id == KnowledgeSource.id)
    stmt = stmt.where(still_shared(of))
    if scope is None:
        return stmt
    if scope.workspace_id is not None:
        stmt = stmt.where(of.workspace_id == scope.workspace_id)
    stmt = stmt.where(*source_filter(scope))
    stmt = stmt.where(*there_at(of, scope.at))
    if scope.path_globs:
        stmt = stmt.where(
            or_(
                *(
                    of.path.like(pattern, escape="\\")
                    for glob in scope.path_globs
                    for pattern in _path_patterns(glob)
                )
            )
        )
    if scope.indexed_after is not None:
        stmt = stmt.where(of.created_at >= _as_utc(scope.indexed_after))
    if scope.indexed_before is not None:
        stmt = stmt.where(of.created_at < _as_utc(scope.indexed_before))
    if scope.namespaces:
        # F40 MCP ACL re-check: an indexed MCP chunk records its origin namespace
        # in ``metadata.mcp_namespace`` (see McpResourceChunker). Re-enforce the
        # connection's namespace entitlement at query time — an MCP chunk survives
        # only if its namespace is allow-listed. Chunks with no ``mcp_namespace``
        # (repo/other content) are unaffected. ``->>`` on Postgres JSONB /
        # ``json_extract`` on SQLite; NULL when the key is absent.
        mcp_ns = of.chunk_metadata["mcp_namespace"].as_string()
        stmt = stmt.where(or_(mcp_ns.is_(None), mcp_ns.in_(list(scope.namespaces))))
    return stmt


#: From when a source can be searched at a past moment (#781).
HISTORY_FROM = func.coalesce(KnowledgeSource.history_from, KnowledgeSource.created_at)


def source_filter(scope: KnowledgeScope) -> list[ColumnElement[bool]]:
    """Which sources ``scope`` names, in its workspace."""
    where: list[ColumnElement[bool]] = []
    if scope.source_types:
        where.append(KnowledgeSource.kind.in_(list(scope.source_types)))
    if scope.source_ids:
        where.append(KnowledgeSource.id.in_(list(scope.source_ids)))
    if scope.repos:
        # The whole repository, never a prefix: ``org/api`` matches a uri equal
        # to it or ending in ``/org/api`` (``.git`` optional), not ``org/api-v2``.
        repo_match = [
            match
            for repo in scope.repos
            for name in (repo, f"{repo}.git")
            for match in (
                KnowledgeSource.uri == name,
                KnowledgeSource.uri.endswith(f"/{name}", autoescape=True),
            )
        ]
        repo_match.append(KnowledgeSource.name.in_(list(scope.repos)))
        if scope.workspace_documents:
            repo_match.append(workspace_wide())
        where.append(or_(*repo_match))
    if scope.workspace_documents is False:
        # Also one that is named after a repository in ``repos``.
        where.append(not_(workspace_wide()))
    return where


def workspace_wide() -> ColumnElement[bool]:
    """Whether a source belongs to the workspace and to no one repository.

    A repository's files and its issues belong to it; so do the issues of a GitLab project.
    """
    tracker = func.coalesce(KnowledgeSource.config["tracker"].as_string(), "")
    return and_(
        KnowledgeSource.kind != KnowledgeSourceKind.REPO,
        KnowledgeSource.repository_connection_id.is_(None),
        tracker.not_in(("github", "gitlab")),
    )


class _holds_text(GenericFunction[bool]):
    """Whether a JSON list holds a text; the two databases spell it differently."""

    type = Boolean()
    inherit_cache = True


@compiles(_holds_text, "postgresql")
def _holds_text_postgres(element: Any, compiler: Any, **kw: Any) -> str:
    return f"jsonb_exists({compiler.process(element.clauses, **kw)})"


@compiles(_holds_text, "sqlite")
def _holds_text_sqlite(element: Any, compiler: Any, **kw: Any) -> str:
    items, value = (compiler.process(clause, **kw) for clause in element.clauses)
    return f"EXISTS (SELECT 1 FROM json_each({items}) WHERE value = {value})"  # nosec B608


def still_shared(of: type[Passage]) -> ColumnElement[bool]:
    """Whether a passage of ``of``, joined with its source, may be read now.

    Always, unless its source is an MCP connection. That one's current settings count, also
    for what was indexed before they changed and for a past date: it is on, and it allows the
    passage's namespace. A connection without a list of namespaces allows every one, as in
    ``scf_mcp.security.resource_in_scope``.
    """
    allowed = KnowledgeSource.config["allowed_namespaces"]
    namespace = of.chunk_metadata["mcp_namespace"].as_string()
    status = KnowledgeSource.config["index_status"].as_string()
    return or_(
        KnowledgeSource.kind != KnowledgeSourceKind.MCP,
        and_(
            func.coalesce(status, "") != "disabled",
            or_(
                func.coalesce(allowed.as_string(), "[]") == "[]",
                _holds_text(allowed, namespace),
            ),
        ),
    )


def in_document(row: Any) -> tuple[int, int, int, str]:
    """Where a passage stands in its document: by its line, or its number where it has none."""
    index = (row.chunk_metadata or {}).get("chunk_index", 0)
    return row.start_line or 0, index, row.end_line or 0, str(row.id)


def passage_tables(at: datetime | None) -> tuple[type[Passage], ...]:
    """What to read: the past passages only when a moment is asked for (#781)."""
    return (RetrievalChunk,) if at is None else (RetrievalChunk, RetrievalChunkPast)


def there_at(of: type[Passage], at: datetime | None) -> list[ColumnElement[bool]]:
    """Which rows of ``of``, joined with their source, were in the index ``at`` a moment."""
    if at is None:
        return []
    where = [of.created_at <= at, at >= HISTORY_FROM]
    if of is RetrievalChunkPast:
        where.append(RetrievalChunkPast.gone_at > at)
    return where


def _to_retrieved(row: Passage, *, score: float) -> RetrievedChunk:
    """Project a passage's ORM row to a contract ``RetrievedChunk``.

    Called inside an open session so the ``source`` relationship can supply
    ``source_uri`` and ``metadata["source_kind"]`` (set last, so stored chunk
    metadata cannot forge it) for attribution. The uri never carries credentials.
    """
    source_uri = strip_uri_credentials(row.source.uri) if row.source is not None else None
    metadata = dict(row.chunk_metadata or {})
    if row.source is not None:
        metadata["source_kind"] = row.source.kind.value
    return RetrievedChunk(
        id=str(row.id),
        content=row.content,
        chunk_type=ChunkType(row.chunk_type.value),
        path=row.path,
        start_line=row.start_line,
        end_line=row.end_line,
        score=score,
        weight=row.weight,
        source_id=str(row.knowledge_source_id),
        source_uri=source_uri,
        metadata=metadata,
    )


# -- BM25 corpus statistics (maintained with every chunk write) ------------ #


def _bump_term_stats(
    session: Session, workspace_id: uuid.UUID, df_delta: Counter[str], *, sign: int
) -> None:
    """Apply signed document-frequency deltas for one workspace (uncommitted).

    A single additive dialect upsert (``df = df + excluded.df``) evaluated by
    the database, so two concurrent indexers in one workspace cannot lose
    each other's increments the way a Python read-modify-write under READ
    COMMITTED did; it also closes the get-or-create race. Rows run in sorted
    term order for a stable lock order. Decrements send a negative ``df``
    (a not-yet-existing term briefly lands at a negative value inside this
    transaction) and are followed by a paged ``df <= 0`` cleanup.
    """
    # Terms beyond the column width (pathological single-token blobs) are not
    # tracked; ``bm25_score`` then reads their df as 0 (maximally rare).
    items = sorted(
        (term, sign * delta)
        for term, delta in df_delta.items()
        if len(term) <= _TERM_MAX_LEN and delta
    )
    if not items:
        return
    ins = _dialect_insert(session, RetrievalTermStat)
    stmt = ins.on_conflict_do_update(
        index_elements=["workspace_id", "term"],
        set_={
            "df": RetrievalTermStat.df + ins.excluded.df,
            "updated_at": func.now(),
        },
    )
    session.execute(
        stmt,
        [{"workspace_id": workspace_id, "term": term, "df": signed} for term, signed in items],
    )
    lowered = [term for term, signed in items if signed < 0]
    if lowered:
        for page in _pages(lowered, _IN_PAGE):
            session.execute(
                delete(RetrievalTermStat).where(
                    RetrievalTermStat.workspace_id == workspace_id,
                    RetrievalTermStat.term.in_(list(page)),
                    RetrievalTermStat.df <= 0,
                )
            )


def _bump_workspace_stat(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    chunks_delta: int,
    tokens_delta: int,
) -> None:
    """Apply signed corpus-total deltas for one workspace (uncommitted).

    Additive dialect upsert keyed on ``workspace_id`` (see
    :func:`_bump_term_stats` for why the arithmetic must happen in the
    database); totals are clamped at zero with ``case`` (``greatest``/``max``
    are not portable across the dialects). The insert side carries the
    clamped delta so a decrement against a missing row inserts zeros.
    """
    if chunks_delta == 0 and tokens_delta == 0:
        return
    ins = _dialect_insert(session, RetrievalWorkspaceStat).values(
        workspace_id=workspace_id,
        chunk_count=max(chunks_delta, 0),
        total_tokens=max(tokens_delta, 0),
    )
    stmt = ins.on_conflict_do_update(
        index_elements=["workspace_id"],
        set_={
            "chunk_count": case(
                (RetrievalWorkspaceStat.chunk_count + chunks_delta < 0, 0),
                else_=RetrievalWorkspaceStat.chunk_count + chunks_delta,
            ),
            "total_tokens": case(
                (RetrievalWorkspaceStat.total_tokens + tokens_delta < 0, 0),
                else_=RetrievalWorkspaceStat.total_tokens + tokens_delta,
            ),
            "updated_at": func.now(),
        },
    )
    session.execute(stmt)


def rebuild_bm25_stats(session_factory: SessionFactory, workspace_id: uuid.UUID) -> int:
    """Correct one workspace's BM25 rows and statistics while it stays in use (#930).

    Idempotent repair for drifted statistics (concurrent-writer losses from
    before the additive upserts, the purge/cascade gap, pre-J pods writing
    ``token_count=0`` chunks during a rolling upgrade). Every chunk is
    tokenised once, in keyset pages of :data:`_REBUILD_PAGE` rows, and its
    ``token_count`` and, on Postgres, ``tsv`` are corrected where they differ.
    Terms longer than the stats column width are excluded from the df table
    but still count toward ``token_count``/``total_tokens``, exactly as the
    store maintains them.

    No lock is held for longer than one page. The chunks and the stored
    statistics are read from one snapshot, and only the difference between them
    is added at the end. A writer moves both by the same amount, so what is
    written meanwhile stays counted. Each page commits on its own; a run
    that stops part-way is finished by the next one. Returns the number of
    chunks read.
    """
    # shortcut: counts stop at zero, so deleting more chunks mid-run than a term's too-low
    # count holds leaves that term a few too high; a second run corrects it.
    chunk_table = cast("Table", RetrievalChunk.__table__)
    with session_factory() as guard, session_factory() as snapshot:
        is_postgres = guard.get_bind().dialect.name == "postgresql"
        if is_postgres:
            # Two rebuilds at once would both add the same difference.
            key = f"rebuild_bm25_stats:{workspace_id}"
            guard.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
            snapshot.connection(execution_options={"isolation_level": "REPEATABLE READ"})

        doc_freq: Counter[str] = Counter()
        chunk_count = 0
        total_tokens = 0
        last_id: uuid.UUID | None = None
        for term, df in snapshot.execute(
            select(RetrievalTermStat.term, RetrievalTermStat.df).where(
                RetrievalTermStat.workspace_id == workspace_id
            )
        ):
            doc_freq[term] = -df
        stored = snapshot.execute(
            select(RetrievalWorkspaceStat.chunk_count, RetrievalWorkspaceStat.total_tokens).where(
                RetrievalWorkspaceStat.workspace_id == workspace_id
            )
        ).one_or_none()
        stored_chunks, stored_tokens = stored or (0, 0)

        update_stmt = update(chunk_table).where(chunk_table.c.id == bindparam("b_id"))
        if is_postgres:
            tsv = cast_(bindparam("b_text"), TSVECTOR)
            update_stmt = update_stmt.where(
                or_(
                    chunk_table.c.token_count != bindparam("b_count"),
                    chunk_table.c.tsv.is_distinct_from(tsv),
                )
            ).values(token_count=bindparam("b_count"), tsv=tsv)
        else:
            update_stmt = update_stmt.values(token_count=bindparam("b_count"))

        while True:
            stmt = select(RetrievalChunk.id, RetrievalChunk.content, RetrievalChunk.path).where(
                RetrievalChunk.workspace_id == workspace_id
            )
            if last_id is not None:
                stmt = stmt.where(RetrievalChunk.id > last_id)
            rows = snapshot.execute(
                stmt.order_by(RetrievalChunk.id.asc()).limit(_REBUILD_PAGE)
            ).all()
            if not rows:
                break
            updates: list[dict[str, Any]] = []
            for row in rows:
                tokens = chunk_tokens(row.content or "", row.path)
                chunk_count += 1
                total_tokens += len(tokens)
                doc_freq.update({t for t in set(tokens) if len(t) <= _TERM_MAX_LEN})
                entry: dict[str, Any] = {"b_id": row.id, "b_count": len(tokens)}
                if is_postgres:
                    entry["b_text"] = tsvector_literal(tokens)
                updates.append(entry)
            # Core (table-level) UPDATE: bindparam names must not equal column
            # names in an executemany UPDATE, and the ORM bulk path would demand
            # the pk under its own name.
            with session_factory() as session:
                session.execute(update_stmt, updates)
                session.commit()
            last_id = rows[-1].id

        drifted = sorted(term for term, delta in doc_freq.items() if delta)
        for page in _pages(drifted, _TERM_INSERT_BATCH):
            with session_factory() as session:
                _bump_term_stats(
                    session, workspace_id, Counter({t: doc_freq[t] for t in page}), sign=+1
                )
                session.commit()
        with session_factory() as session:
            _bump_workspace_stat(
                session,
                workspace_id,
                chunks_delta=chunk_count - stored_chunks,
                tokens_delta=total_tokens - stored_tokens,
            )
            session.commit()
    return chunk_count


def _unstorable(rows: Sequence[Any], removals: Removals) -> list[uuid.UUID]:
    """The passages with words, in their text or their title, that must not be stored."""
    by_path: dict[str | None, list[Any]] = {}
    for row in sorted(rows, key=in_document):
        by_path.setdefault(row.path, []).append(row)
    found = []
    for path, of_path in by_path.items():
        masked = mask_passages(removals, path, of_path)
        for row, clean in zip(of_path, masked, strict=True):
            if clean != row.content or any(
                redact_secrets(said) != said or removals.mask(said) != said
                for said in (row.content, title_of(row))
            ):
                found.append(row.id)
    return found


class PgVectorStore:
    """Semantic (dense) retrieval over pgvector. Implements ``KnowledgeStore``."""

    def __init__(
        self,
        session_factory: SessionFactory,
        embedding_client: EmbeddingClient | None,
        *,
        search_timeout_ms: int | None = None,
        removal_key: RemovalKey | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._embedding = embedding_client
        self._removal_key = removal_key
        self._search_timeout_ms = search_timeout_ms

    @property
    def has_embedder(self) -> bool:
        """Whether a real embedding client is configured (ADR-0018)."""
        return self._embedding is not None

    # -- indexing -------------------------------------------------------- #

    def index(
        self, source_id: str, chunks: list[Chunk], *, defer_embedding: bool = False
    ) -> IndexResult:
        """Embed and persist ``chunks`` for ``source_id`` (idempotent by path and hash).

        A chunk already stored at its path with the same content hash is
        skipped; identical content at another path is stored again (every
        file stays retrievable by its path) with the stored vector, not a new
        provider call. ``defer_embedding`` writes the rows without calling
        the provider; the embedding backlog (:meth:`embed_missing`) fills
        them in. Rows commit in batches of :data:`_EMBED_BATCH`: a batch the
        database refuses is rolled back and reported in ``errors``, and the
        other batches are kept; when it refuses every batch, the error is raised.
        """
        source_uuid = uuid.UUID(str(source_id))
        with self._session_factory() as session:
            source = session.get(KnowledgeSource, source_uuid)
            if source is None:
                raise KnowledgeSourceNotFoundError(source_id)
            workspace_id = source.workspace_id
            # Masked by the sync already, but a fact may have been removed since it began.
            removals = Removals.of(session, workspace_id, self._removal_key)
            chunks = redacted_chunks(chunks, removals.mask)
            # A document that a person deleted stays out (#761).
            kept_out = set(
                session.scalars(
                    select(WorldDocument.path).where(
                        WorldDocument.knowledge_source_id == source_uuid,
                        WorldDocument.deleted_at.is_not(None),
                        WorldDocument.deleted_by != SYNC_ACTOR,
                    )
                )
            )
            given = len(chunks)
            chunks = [c for c in chunks if c.path is None or c.path not in kept_out]
            is_postgres = session.get_bind().dialect.name == "postgresql"

            # Only the paths being written: a sync writing batch by batch never
            # reads the whole source's rows once per batch.
            paths = sorted({c.path for c in chunks if c.path is not None})
            by_path = select(RetrievalChunk.path, RetrievalChunk.content_hash).where(
                RetrievalChunk.knowledge_source_id == source_uuid
            )
            queries = [
                by_path.where(RetrievalChunk.path.in_(list(p))) for p in _pages(paths, _IN_PAGE)
            ]
            if any(c.path is None for c in chunks):
                queries.append(by_path.where(RetrievalChunk.path.is_(None)))
            existing = {(path, h) for query in queries for path, h in session.execute(query)}

            pending: list[tuple[Chunk, str]] = []
            seen: set[tuple[str | None, str]] = set()
            skipped = given - len(chunks)
            for chunk in chunks:
                key = (chunk.path, chunk.content_hash or _hash(chunk.content))
                if key in existing or key in seen:
                    skipped += 1
                    continue
                seen.add(key)
                pending.append((chunk, key[1]))

            # Vectors already stored for this content (a copy or a rename).
            stored_hashes = sorted({h for _, h in pending})
            known: dict[str, list[float]] = {}
            for page in _pages(stored_hashes, _IN_PAGE):
                for content_hash, vector in session.execute(
                    select(RetrievalChunk.content_hash, RetrievalChunk.embedding)
                    .where(RetrievalChunk.knowledge_source_id == source_uuid)
                    .where(RetrievalChunk.content_hash.in_(list(page)))
                    .where(RetrievalChunk.embedding.isnot(None))
                ):
                    known.setdefault(content_hash, list(cast("list[float]", vector)))

        indexed = 0
        errors: list[str] = []
        refused: SQLAlchemyError | None = None
        for batch in _pages(pending, _EMBED_BATCH):
            # No embedder configured (ADR-0018): chunks are stored without
            # embeddings so BM25-only search still works — never faked vectors.
            # Embedded before any statistics row is locked.
            vectors: dict[str, list[float] | None] = {h: known.get(h) for _, h in batch}
            missing = {h: c.content for c, h in batch if vectors[h] is None}
            if self._embedding is not None and not defer_embedding and missing:
                embedded = self._embedding.embed(list(missing.values()))
                for content_hash, vector in zip(missing, embedded, strict=True):
                    vectors[content_hash] = list(vector)
            try:
                self._write_batch(source_uuid, workspace_id, batch, vectors, is_postgres)
            except SQLAlchemyError as exc:
                refused = exc
                paths = sorted({c.path or "" for c, _ in batch})
                shown = ", ".join(paths[:5]) + (", ..." if len(paths) > 5 else "")
                errors.append(
                    f"write of {len(batch)} chunks failed ({shown}): {type(exc).__name__}"
                )
                continue
            indexed += len(batch)
        if refused is not None and indexed == 0:
            raise refused  # every batch refused: the store is misconfigured, not one bad row

        return IndexResult(
            source_id=str(source_id), indexed=indexed, skipped=skipped, errors=errors
        )

    def redactor(self, source_id: str) -> Callable[[str], str]:
        """What masks text before it is stored: credentials, and words removed for good."""
        with self._session_factory() as session:
            source = session.get(KnowledgeSource, uuid.UUID(str(source_id)))
            if source is None:
                return redact_secrets
            removals = Removals.of(session, source.workspace_id, self._removal_key)
        return lambda text: removals.mask(redact_secrets(text))

    def _write_batch(
        self,
        source_uuid: uuid.UUID,
        workspace_id: uuid.UUID,
        batch: Sequence[tuple[Chunk, str]],
        vectors: Mapping[str, list[float] | None],
        is_postgres: bool,
    ) -> None:
        """Insert one batch of rows and move the BM25 statistics with them, in one transaction."""
        with self._session_factory() as session:
            # A fact may have been removed while this was embedded. No removal ends between this
            # and the commit, so the next one finds these rows.
            if is_postgres:
                lock = func.pg_advisory_xact_lock_shared(names_lock(workspace_id))
                session.execute(select(lock))
            removals = Removals.of(session, workspace_id, self._removal_key)
            df_delta: Counter[str] = Counter()
            tokens_total = 0
            for given, given_hash in batch:
                [chunk] = redacted_chunks([given], removals.mask)
                masked = chunk is not given
                content_hash = chunk.content_hash or given_hash
                tokens = chunk_tokens(chunk.content, chunk.path)
                tokens_total += len(tokens)
                df_delta.update(set(tokens))
                metadata = dict(chunk.metadata)
                if chunk.symbol and chunk.chunk_type is ChunkType.CODE:
                    # The tree-sitter symbol, else lost at the store (D-c).
                    metadata.setdefault("symbol", chunk.symbol)
                row = RetrievalChunk(
                    workspace_id=workspace_id,
                    knowledge_source_id=source_uuid,
                    chunk_type=chunk.chunk_type.value,
                    weight=chunk.weight,
                    content=chunk.content,
                    path=chunk.path,
                    start_line=chunk.start_line,
                    end_line=chunk.end_line,
                    language=chunk.language,
                    content_hash=content_hash,
                    chunk_metadata=metadata,
                    # Of the words as they were: the backlog makes a new one.
                    embedding=None if masked else vectors[given_hash],
                    token_count=len(tokens),
                    is_instruction=is_instruction_path(chunk.path),
                )
                if is_postgres:
                    # The tokens themselves as lexemes, written without any
                    # text-search parser (see ``scf_knowledge.text``).
                    tsv: Any = cast_(tsvector_literal(tokens), TSVECTOR)
                    row.tsv = tsv
                session.add(row)

            # BM25 statistics move in the same transaction as the chunk writes.
            _bump_term_stats(session, workspace_id, df_delta, sign=+1)
            _bump_workspace_stat(
                session, workspace_id, chunks_delta=len(batch), tokens_delta=tokens_total
            )
            session.commit()

    def embed_missing(self, source_id: str) -> tuple[int, list[str]]:
        """Embed this source's ``embedding IS NULL`` rows; ``(embedded, errors)``.

        Rows indexed before an embedder was configured (BM25-only mode, or
        pre-J hash vectors NULLed by migration 0042) are never re-indexed, since
        content-hash dedup skips them, so every sync calls this after its own
        writes. Each batch of :data:`_EMBED_BATCH` rows commits on its own and
        touches only ``embedding``, so no statistics lock is held while the
        provider answers and a failure never undoes newly indexed chunks. A
        batch the provider rejects is retried one row at a time; a row that
        still fails is skipped and reported, so one bad row cannot block the
        rest of the backlog.
        """
        if self._embedding is None:
            return 0, []
        source_uuid = uuid.UUID(str(source_id))
        embedded = 0
        errors: list[str] = []
        last_id: uuid.UUID | None = None
        while True:
            with self._session_factory() as session:
                stmt = select(RetrievalChunk.id, RetrievalChunk.content).where(
                    RetrievalChunk.knowledge_source_id == source_uuid,
                    RetrievalChunk.embedding.is_(None),
                )
                if last_id is not None:
                    stmt = stmt.where(RetrievalChunk.id > last_id)
                batch = session.execute(
                    stmt.order_by(RetrievalChunk.id.asc()).limit(_EMBED_BATCH)
                ).all()
            if not batch:
                return embedded, errors
            last_id = batch[-1].id
            vectors = self._embed_rows(batch, errors)
            if vectors:
                with self._session_factory() as session:
                    for row_id, vector in vectors.items():
                        row = session.get(RetrievalChunk, row_id)
                        if row is not None and row.embedding is None:
                            row.embedding = vector
                            embedded += 1
                    session.commit()

    def _embed_rows(self, batch: Sequence[Any], errors: list[str]) -> dict[uuid.UUID, list[float]]:
        assert self._embedding is not None
        try:
            vectors = self._embedding.embed([row.content for row in batch])
            return {row.id: list(v) for row, v in zip(batch, vectors, strict=True)}
        except INTERRUPTS:
            raise
        except Exception as exc:
            if len(batch) == 1:
                errors.append(f"chunk {batch[0].id}: {type(exc).__name__}")
                return {}
        out: dict[uuid.UUID, list[float]] = {}
        for row in batch:
            out.update(self._embed_rows([row], errors))
        return out

    def refresh_counts(self, source_id: str) -> None:
        """Store this source's chunk and file counts on its row (#675).

        ``GET /knowledge/sources`` reads them there, so the aggregate runs once
        per sync instead of once per page load.
        """
        source_uuid = uuid.UUID(str(source_id))
        with self._session_factory() as session:
            chunks, embedded, files, newest = session.execute(
                select(
                    func.count(RetrievalChunk.id),
                    func.count(RetrievalChunk.embedding),
                    func.count(RetrievalChunk.path.distinct()),
                    func.max(RetrievalChunk.created_at),
                ).where(RetrievalChunk.knowledge_source_id == source_uuid)
            ).one()
            session.execute(
                update(KnowledgeSource)
                .where(KnowledgeSource.id == source_uuid)
                .values(
                    chunk_count=chunks,
                    embedded_chunk_count=embedded,
                    file_count=files,
                    newest_chunk_at=newest,
                )
            )
            session.commit()

    # -- introspection / deletion (foundation for sync, Task 1.4) -------- #

    def source_paths(self, source_id: str) -> set[str]:
        """Return the distinct, non-null ``path`` values indexed for a source."""
        source_uuid = uuid.UUID(str(source_id))
        with self._session_factory() as session:
            rows = session.scalars(
                select(RetrievalChunk.path)
                .where(RetrievalChunk.knowledge_source_id == source_uuid)
                .where(RetrievalChunk.path.isnot(None))
                .distinct()
            )
            return {path for path in rows if path is not None}

    def files_read(self, source_id: str) -> dict[str, str]:
        """For each file the file reader read, what its bytes were known by (#784)."""
        mark = RetrievalChunk.chunk_metadata["file"].as_string()
        with self._session_factory() as session:
            rows = session.execute(
                select(RetrievalChunk.path, mark)
                .where(RetrievalChunk.knowledge_source_id == uuid.UUID(str(source_id)))
                .where(RetrievalChunk.path.isnot(None), mark.isnot(None))
            )
            return {path or "": found for path, found in rows}

    def scan_pages(self, source_id: str) -> tuple[int, int] | None:
        """How many pages of scans may be read, today still and in a day (#785)."""
        with self._session_factory() as session:
            source = session.get(KnowledgeSource, uuid.UUID(str(source_id)))
            return scan_pages(session, source, now=datetime.now(UTC)) if source else None

    def scans_used(self, source_id: str, pages: int) -> None:
        """Count ``pages`` of scans that were read."""
        with self._session_factory() as session:
            source = session.get(KnowledgeSource, uuid.UUID(str(source_id)))
            if source is not None:
                scans_used(session, source, pages, now=datetime.now(UTC))
            session.commit()

    def files_refused(self, source_id: str) -> dict[str, tuple[str, str | None, int]]:
        """The files the file reader did not read (``scf_knowledge.sync.Refusal``)."""
        with self._session_factory() as session:
            refused = session.scalar(
                select(KnowledgeSource.refused_files).where(
                    KnowledgeSource.id == uuid.UUID(str(source_id))
                )
            )
            return {path: (mark, why, lost) for path, (mark, why, lost) in (refused or {}).items()}

    def keep_refused(
        self, source_id: str, refused: Mapping[str, tuple[str, str | None, int]]
    ) -> None:
        """Store what :meth:`files_refused` gives at the next sync."""
        with self._session_factory() as session:
            session.execute(
                update(KnowledgeSource)
                .where(KnowledgeSource.id == uuid.UUID(str(source_id)))
                .values(refused_files={path: list(known) for path, known in refused.items()})
            )
            session.commit()

    def delete_source_paths(self, source_id: str, paths: Iterable[str]) -> int:
        """Delete every chunk of ``source_id`` whose ``path`` is in ``paths``.

        Returns the number of rows removed. Used by incremental sync to drop the
        chunks of files that changed (before re-indexing) or were deleted.
        """
        return self._delete_in(uuid.UUID(str(source_id)), RetrievalChunk.path, paths)

    def forget_past(self, source_id: str, gone: Callable[[str], bool]) -> None:
        """Delete the past passages of ``source_id`` at the paths that ``gone`` names (#781)."""
        source_uuid = uuid.UUID(str(source_id))
        past = RetrievalChunkPast
        with self._session_factory() as session:
            paths = session.scalars(
                select(past.path).where(past.knowledge_source_id == source_uuid).distinct()
            ).all()
            for page in _pages(sorted(p for p in paths if p and gone(p)), _IN_PAGE):
                session.execute(
                    delete(past)
                    .where(past.knowledge_source_id == source_uuid, past.path.in_(list(page)))
                    .execution_options(synchronize_session=False)
                )
            session.commit()

    def documents_gone(self, source_id: str, paths: Iterable[str]) -> None:
        """Mark the documents at ``paths`` as gone from their source (#761).

        Only a mark: what reads documents withdraws their facts, or takes the mark off
        again when the source turns out to have them.
        """
        with self._session_factory() as session:
            for page in _pages(sorted(paths), _IN_PAGE):
                session.execute(
                    update(WorldDocument)
                    .where(
                        WorldDocument.knowledge_source_id == uuid.UUID(str(source_id)),
                        WorldDocument.path.in_(list(page)),
                        WorldDocument.deleted_at.is_(None),
                    )
                    .values(
                        deleted_at=datetime.now(UTC),
                        status=case((WorldDocument.status == "done", "done"), else_="cancelled"),
                        lease_until=None,
                    )
                )
            session.commit()

    def delete_chunk_ids(self, source_id: str, ids: Iterable[uuid.UUID]) -> int:
        """Delete these chunks of ``source_id`` for good: no past date finds them."""
        return self._delete_in(uuid.UUID(str(source_id)), RetrievalChunk.id, ids, keep=False)

    def delete_stale(self, source_id: str, current: Mapping[str, Collection[str]]) -> int:
        """Delete chunks at ``current``'s paths whose hash is not listed for that path.

        Sync calls this *after* indexing the new chunks, so a re-chunked file
        (a changed file, or every file after a chunker change) is replaced
        without a window in which the source has no chunks for it.
        """
        source_uuid = uuid.UUID(str(source_id))
        stale: list[uuid.UUID] = []
        with self._session_factory() as session:
            for page in _pages(sorted(current), _IN_PAGE):
                rows = session.execute(
                    select(RetrievalChunk.id, RetrievalChunk.path, RetrievalChunk.content_hash)
                    .where(RetrievalChunk.knowledge_source_id == source_uuid)
                    .where(RetrievalChunk.path.in_(list(page)))
                ).all()
                stale.extend(
                    row.id for row in rows if row.content_hash not in current.get(row.path, ())
                )
        return self._delete_in(source_uuid, RetrievalChunk.id, stale)

    def delete_source(
        self, source_id: str, *, progress: Callable[[int], None] | None = None
    ) -> int:
        """Delete ``source_id``, its chunks and its sync history; how many chunks (#673).

        Stopped part-way, the source stays and the next call carries on.
        ``progress`` gets the chunks deleted so far.
        """
        removed = self.delete_chunks(source_id, progress=progress)
        with self._session_factory() as session:
            # The database cascades to the source's sync runs and resource ledger.
            session.execute(
                delete(KnowledgeSource).where(KnowledgeSource.id == uuid.UUID(str(source_id)))
            )
            session.commit()
        return removed

    def delete_chunks(
        self, source_id: str, *, progress: Callable[[int], None] | None = None
    ) -> int:
        """Delete every chunk of ``source_id``, past ones too, and keep the source; how many.

        A page of chunks at a time, each page its own transaction that backs its
        BM25 statistics out, so a large source never holds the workspace's
        statistics locked for long.
        """
        source_uuid = uuid.UUID(str(source_id))
        with self._session_factory() as session:
            session.execute(
                delete(RetrievalChunkPast).where(
                    RetrievalChunkPast.knowledge_source_id == source_uuid
                )
            )
            session.commit()
        removed = 0
        while True:
            with self._session_factory() as session:
                page = session.scalars(
                    select(RetrievalChunk.id)
                    .where(RetrievalChunk.knowledge_source_id == source_uuid)
                    .limit(_IN_PAGE)
                ).all()
            if not page:
                break
            removed += self._delete_in(source_uuid, RetrievalChunk.id, page, keep=False)
            if progress is not None:
                progress(removed)
        return removed

    def _delete_in(
        self, source_uuid: uuid.UUID, column: Any, values: Iterable[Any], *, keep: bool = True
    ) -> int:
        """Delete this source's rows whose ``column`` is in ``values``; back out stats.

        With ``keep``, the documents' passages among them stay to be searched at a past
        date (#781), written in the same transaction. Not one with words that must not be
        stored: it may be older than the rule, or than the removal, that masks them.
        """
        # Sorted, so concurrent deletes page through rows in the same order.
        value_list = sorted(set(values))
        if not value_list:
            return 0
        with self._session_factory() as session:
            # DELETE … RETURNING (no pre-SELECT): statistics are backed out
            # for exactly the rows this statement removed, so a row committed
            # concurrently between a read and a delete can neither be deleted
            # unaccounted nor backed out twice. The IN list is paged.
            df_by_workspace: dict[uuid.UUID, Counter[str]] = {}
            totals_by_workspace: dict[uuid.UUID, tuple[int, int]] = {}
            removed = 0
            removals = None
            for page in _pages(value_list, _IN_PAGE):
                gone = (
                    RetrievalChunk.knowledge_source_id == source_uuid,
                    column.in_(list(page)),
                )
                if keep:
                    # In the database, so that no vector passes through here. Two deletes of
                    # the same rows at once keep them once.
                    columns = cast("Table", RetrievalChunk.__table__).columns
                    session.execute(
                        _dialect_insert(session, RetrievalChunkPast)
                        .from_select(
                            [*columns.keys(), "gone_at"],
                            select(*columns, func.now()).where(*gone, *_KEPT_AS_PAST),
                        )
                        .on_conflict_do_nothing()
                    )
                rows = session.execute(
                    delete(RetrievalChunk)
                    .where(*gone)
                    .returning(
                        RetrievalChunk.id,
                        RetrievalChunk.workspace_id,
                        RetrievalChunk.chunk_type,
                        RetrievalChunk.content,
                        RetrievalChunk.path,
                        RetrievalChunk.start_line,
                        RetrievalChunk.end_line,
                        RetrievalChunk.chunk_metadata,
                        RetrievalChunk.token_count,
                    )
                ).all()
                removed += len(rows)
                kept = [r for r in rows if keep and r.chunk_type not in _NO_DOCUMENT]
                if kept:
                    if removals is None:
                        removals = Removals.of(session, kept[0].workspace_id, self._removal_key)
                    if unstorable := _unstorable(kept, removals):
                        session.execute(
                            delete(RetrievalChunkPast)
                            .where(RetrievalChunkPast.id.in_(unstorable))
                            .execution_options(synchronize_session=False)
                        )
                for row in rows:
                    tokens = chunk_tokens(row.content, row.path)
                    df_by_workspace.setdefault(row.workspace_id, Counter()).update(set(tokens))
                    chunks_n, tokens_n = totals_by_workspace.get(row.workspace_id, (0, 0))
                    totals_by_workspace[row.workspace_id] = (
                        chunks_n + 1,
                        tokens_n + (row.token_count or len(tokens)),
                    )
            if removed:
                for workspace_id, df_delta in df_by_workspace.items():
                    _bump_term_stats(session, workspace_id, df_delta, sign=-1)
                for workspace_id, (chunks_n, tokens_n) in totals_by_workspace.items():
                    _bump_workspace_stat(
                        session,
                        workspace_id,
                        chunks_delta=-chunks_n,
                        tokens_delta=-tokens_n,
                    )
            session.commit()
            return removed

    # -- search ---------------------------------------------------------- #

    def search(self, query: str, scope: KnowledgeScope, k: int = 10) -> list[RetrievedChunk]:
        """Return the ``k`` chunks most cosine-similar to ``query``.

        Raises :class:`VectorLegUnconfiguredError` when no embedder is
        configured (ADR-0018) — never a silent keyword or empty substitute.
        """
        if self._embedding is None:
            raise VectorLegUnconfiguredError(
                "vector search requires a configured embedder "
                "(set SCF_EMBEDDING_PROVIDER); the BM25 leg remains available"
            )
        query_vector = self._embedding.embed_query(query)
        with _search_session(self._session_factory, self._search_timeout_ms) as session:
            if session.get_bind().dialect.name == "postgresql":
                return self._search_postgres(session, query_vector, scope, k)
            return self._search_python(session, query_vector, scope, k)

    def _search_postgres(
        self, session: Session, query_vector: list[float], scope: KnowledgeScope, k: int
    ) -> list[RetrievedChunk]:
        found: list[tuple[Passage, float]] = []
        for of in passage_tables(scope.at):
            distance = of.embedding.cosine_distance(query_vector)
            stmt: Select = select(of, distance.label("distance")).where(of.embedding.isnot(None))
            stmt = _scope_filter(stmt, scope, of).order_by(distance.asc()).limit(k)
            found.extend((row, float(dist)) for row, dist in session.execute(stmt))
        if scope.at is not None:
            found.sort(key=lambda item: item[1])
        return [_to_retrieved(row, score=1.0 - distance) for row, distance in found[:k]]

    def _search_python(
        self, session: Session, query_vector: list[float], scope: KnowledgeScope, k: int
    ) -> list[RetrievedChunk]:
        rows: list[Passage] = [
            row
            for of in passage_tables(scope.at)
            for row in session.scalars(
                _scope_filter(select(of).where(of.embedding.isnot(None)), scope, of)
            )
        ]
        query_arr = np.asarray(query_vector, dtype=np.float64)
        query_norm = float(np.linalg.norm(query_arr))
        scored: list[tuple[float, Passage]] = []
        for row in rows:
            vector = np.asarray(row.embedding, dtype=np.float64)
            norm = float(np.linalg.norm(vector))
            similarity = (
                float(query_arr @ vector / (query_norm * norm))
                if query_norm > 0.0 and norm > 0.0
                else 0.0
            )
            scored.append((similarity, row))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [_to_retrieved(row, score=score) for score, row in scored[:k]]


class Bm25Store:
    """Lexical retrieval: exact Okapi BM25 on both dialects (ADR-0017).

    Postgres runs *candidate-then-rescore* — an OR ``tsquery`` over the query
    terms selects up to 200 candidates by the summed IDF of the terms each
    holds, then ``ts_rank_cd`` (workspace/scope filtered), then
    :func:`bm25_score` rescores them with the incrementally maintained corpus
    statistics. SQLite scores every in-scope chunk with the
    same function and statistics, so both dialects rank identically. A code
    chunk whose stored symbol the query writes as an identifier
    (:func:`~scf_knowledge.text.identifier_terms`) gets the definition boost of
    :func:`bm25_score`, so ``PgVectorStore`` finds the class before its callers.
    """

    def __init__(
        self, session_factory: SessionFactory, *, search_timeout_ms: int | None = None
    ) -> None:
        self._session_factory = session_factory
        self._search_timeout_ms = search_timeout_ms

    def search(self, query: str, scope: KnowledgeScope, k: int = 10) -> list[RetrievedChunk]:
        """Return up to ``k`` chunks ranked by BM25 relevance to ``query``."""
        # Shared query view (stopwords dropped identically on both dialects):
        # a stopword-only query returns [] everywhere.
        query_terms = _query_terms_of(query)
        if not query_terms:
            return []
        with _search_session(self._session_factory, self._search_timeout_ms) as session:
            df, n_docs, avg_len = self._load_stats(session, scope, query_terms)
            # Each scored term adds a clause to the candidate query; keep the rarest
            # ones, chosen from the same statistics on both dialects.
            query_terms = cap_query_terms(query_terms, df if n_docs > 0 else None)
            # Only a symbol among the scored query terms can earn the definition boost.
            identifiers = identifier_terms(query).intersection(query_terms)
            if session.get_bind().dialect.name == "postgresql":
                candidates = [
                    row
                    for of in passage_tables(scope.at)
                    for row in self._candidates_postgres(
                        session, query_terms, scope, identifiers, df, n_docs, of
                    )
                ]
                corpus: list[Passage] | None = None
            else:
                candidates = self._corpus(session, scope)
                corpus = candidates
            if not candidates:
                return []

            if n_docs <= 0:
                # No maintained statistics (rows written outside the store, or
                # a pre-migration index): derive them from the visible corpus
                # — identically on both dialects — instead of ranking blind.
                if corpus is None:
                    corpus = self._corpus(session, scope)
                df, n_docs, avg_len = self._derive_stats(corpus, query_terms)
            if n_docs <= 0:
                return []

            scored = [
                (
                    bm25_score(
                        query_terms,
                        chunk_tokens(row.content, row.path),
                        df,
                        n_docs,
                        avg_len,
                        symbol=_defined_symbol(row, identifiers),
                    ),
                    row,
                )
                for row in candidates
            ]
            ranked = [(score, row) for score, row in scored if score > 0.0]
            # Deterministic across dialects, ties included: chunk ids are
            # random UUIDs, so they must never break a tie.
            ranked.sort(key=lambda item: (-item[0], item[1].path or "", item[1].content))
            results = []
            for score, row in ranked[:k]:
                hit = _to_retrieved(row, score=score)
                # Set last so stored chunk metadata cannot claim it.
                hit.metadata[DEFINES_QUERY_IDENTIFIER] = _defines_identifier(row, identifiers)
                results.append(hit)
            return results

    @staticmethod
    def _corpus(session: Session, scope: KnowledgeScope) -> list[Passage]:
        return [
            row
            for of in passage_tables(scope.at)
            for row in session.scalars(_scope_filter(select(of), scope, of))
        ]

    def _candidates_postgres(
        self,
        session: Session,
        query_terms: list[str],
        scope: KnowledgeScope,
        identifiers: frozenset[str],
        df: Mapping[str, int],
        n_docs: int,
        of: type[Passage],
    ) -> list[Passage]:
        # OR semantics keep BM25's recall (``plainto_tsquery`` ANDs and loses
        # it). The query is the exact tokens as quoted lexemes, matching the
        # stored vector built the same way, so a candidate contains a query
        # token exactly as ``tokenize`` sees it (``retry`` never matches
        # ``retry_count``; ``__all__`` matches itself).
        assert all(_SAFE_LEXEME_RE.fullmatch(term) for term in query_terms), (
            "query terms must be tokenizer output (no quote or backslash)"
        )
        ts_query = cast_(tsquery_literal(query_terms), TSQUERY)
        # ``tsv`` is set by every writer and backfilled for every pre-existing
        # row by migration 0042, so query it directly — the GIN index
        # ``ix_retrieval_chunk_tsv`` is usable (a ``coalesce`` wrapper was not).
        rank = func.ts_rank_cd(of.tsv, ts_query)
        # ``ts_rank_cd`` has no IDF: chunks dense in a common term (a file
        # extension) filled the pool and pushed out the one holding the rare
        # term (#564). Rank first by the summed IDF of the terms a chunk holds.
        idf = {term: _idf(df.get(term, 0), n_docs) for term in query_terms}
        idf_held = sum(
            (
                case(
                    (of.tsv.op("@@")(cast_(tsquery_literal([term]), TSQUERY)), weight),
                    else_=0.0,
                )
                for term, weight in idf.items()
            ),
            start=cast_(0.0, Float),
        )
        # Ties at either cut break on a stable key, so every index of the same
        # corpus yields the same candidates (spec J §2.4.1). Never a random id:
        # chunk and source ids are minted per ingest.
        stable_key = (
            of.path,
            of.start_line,
            of.content_hash,
        )
        ranked = (
            _scope_filter(select(of, idf_held), scope, of)
            .order_by(idf_held.desc(), rank.desc(), *stable_key)
            .limit(_BM25_CANDIDATE_LIMIT)
        )
        # Common words match much of the corpus, and unpacking all those vectors to
        # rank them took seconds (#927). So look for the rarest terms first: once a full
        # pool holds more IDF than all the terms left out add up to, no chunk without
        # one of the rare terms can be in it, and the pool is the one all terms give.
        pool: dict[uuid.UUID, Passage] = {}
        for rare, left_out in _rarest_first(idf, df):
            rows = session.execute(
                ranked.where(of.tsv.op("@@")(cast_(tsquery_literal(rare), TSQUERY)))
            ).all()
            pool = {row.id: row for row, _ in rows}
            # Not on a tie: ``ts_rank_cd`` decides those.
            if len(rows) == _BM25_CANDIDATE_LIMIT and rows[-1][1] > left_out + 1e-6:
                break
        if identifiers:
            # A definition names its symbol once, so ``ts_rank_cd`` cuts it
            # below its users; add the chunks defining a queried symbol so the
            # rescore boosts them here as SQLite does (#267). Capped like the pool.
            symbol = func.lower(of.chunk_metadata["symbol"].as_string())
            defining = (
                _scope_filter(
                    select(of).where(
                        # The boost needs the name in the chunk, so no other term counts.
                        of.tsv.op("@@")(cast_(tsquery_literal(sorted(identifiers)), TSQUERY)),
                        symbol.in_(sorted(identifiers)),
                    ),
                    scope,
                    of,
                )
                .order_by(*stable_key)
                .limit(_BM25_CANDIDATE_LIMIT)
            )
            pool.update((row.id, row) for row in session.scalars(defining))
        return list(pool.values())

    @staticmethod
    def _load_stats(
        session: Session, scope: KnowledgeScope, query_terms: list[str]
    ) -> tuple[dict[str, int], int, float]:
        """Read maintained BM25 statistics; ``n_docs == 0`` when none exist.

        Statistics are kept per workspace (spec J §2.5); a search with no
        workspace in scope reads the global sums, so the same corpus yields
        the same statistics — and therefore the same ranking — on both
        dialects.
        """
        tracked = [term for term in query_terms if len(term) <= _TERM_MAX_LEN]
        if scope.workspace_id is not None:
            totals = session.scalar(
                select(RetrievalWorkspaceStat).where(
                    RetrievalWorkspaceStat.workspace_id == scope.workspace_id
                )
            )
            if totals is None or totals.chunk_count <= 0:
                return {}, 0, 1.0
            n_docs = totals.chunk_count
            avg_len = totals.total_tokens / n_docs or 1.0
            df: dict[str, int] = {}
            for page in _pages(tracked, _IN_PAGE):
                df.update(
                    {
                        term: int(value)
                        for term, value in session.execute(
                            select(RetrievalTermStat.term, RetrievalTermStat.df).where(
                                RetrievalTermStat.workspace_id == scope.workspace_id,
                                RetrievalTermStat.term.in_(list(page)),
                            )
                        ).all()
                    }
                )
            return df, n_docs, avg_len

        chunks_total, tokens_total = session.execute(
            select(
                func.coalesce(func.sum(RetrievalWorkspaceStat.chunk_count), 0),
                func.coalesce(func.sum(RetrievalWorkspaceStat.total_tokens), 0),
            )
        ).one()
        n_docs = int(chunks_total or 0)
        if n_docs <= 0:
            return {}, 0, 1.0
        avg_len = int(tokens_total or 0) / n_docs or 1.0
        df = {}
        for page in _pages(tracked, _IN_PAGE):
            df.update(
                {
                    term: int(value)
                    for term, value in session.execute(
                        select(
                            RetrievalTermStat.term,
                            func.coalesce(func.sum(RetrievalTermStat.df), 0),
                        )
                        .where(RetrievalTermStat.term.in_(list(page)))
                        .group_by(RetrievalTermStat.term)
                    ).all()
                }
            )
        return df, n_docs, avg_len

    @staticmethod
    def _derive_stats(
        corpus: Sequence[Passage], query_terms: list[str]
    ) -> tuple[dict[str, int], int, float]:
        """Corpus statistics computed in Python (no maintained stats present)."""
        if not corpus:
            return {}, 0, 1.0
        wanted = set(query_terms)
        doc_freq: Counter[str] = Counter()
        total_tokens = 0
        for row in corpus:
            tokens = chunk_tokens(row.content, row.path)
            total_tokens += len(tokens)
            doc_freq.update(set(tokens) & wanted)
        n_docs = len(corpus)
        return dict(doc_freq), n_docs, (total_tokens / n_docs or 1.0)
