"""Postgres-backed integration tests for the stores (plan Task 1.2, RAG spine).

These exercise the *real* Postgres code paths the SQLite unit tests can only
approximate: pgvector ``cosine_distance`` ordering and BM25
candidate-then-rescore (OR ``tsquery`` candidates by ``ts_rank_cd``, rescored
with exact Okapi BM25 — spec J §2.5, ADR-0017), including the proof that
SQLite and Postgres rank the same corpus identically and that migration
``0042_retrieval_bm25_stats`` backfills statistics for pre-existing chunks.
They use the shared ``pg_engine`` fixture (root ``conftest.py``), which yields
a pgvector-enabled Postgres from ``SCF_TEST_DATABASE_URL`` or a
``testcontainers`` container, and otherwise **skips** with a parked reason —
never faked. This is the Phase-2 / CI verification of the live retrieval path.
"""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Callable, Iterator

import pytest
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts.dtos import Chunk, KnowledgeScope
from scf_db.base import Base
from scf_db.models import (
    KnowledgeSource,
    KnowledgeSyncRun,
    MCPIndexedResource,
    RetrievalChunk,
    RetrievalTermStat,
    RetrievalWorkspaceStat,
    Workspace,
)
from scf_db.session import create_session_factory
from scf_knowledge import stores
from scf_knowledge.embeddings import DeterministicEmbeddingClient
from scf_knowledge.stores import (
    Bm25Store,
    PgVectorStore,
    SearchTimeoutError,
    rebuild_bm25_stats,
)
from scf_knowledge.text import chunk_tokens

# pg_engine is a session-scoped Engine; importing the fixture name is enough.
pytestmark = pytest.mark.usefixtures("pg_engine")


@pytest.fixture
def pg_session_factory(pg_engine) -> Iterator[sessionmaker[Session]]:
    Base.metadata.create_all(pg_engine)
    try:
        yield sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)
    finally:
        Base.metadata.drop_all(pg_engine)


def _seed(factory: sessionmaker[Session]) -> tuple[uuid.UUID, uuid.UUID]:
    with factory() as session:
        workspace = Workspace(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")
        session.add(workspace)
        session.flush()
        source = KnowledgeSource(
            workspace_id=workspace.id, kind="repo", name="api", uri="github.com/org/api"
        )
        session.add(source)
        session.flush()
        ids = (workspace.id, source.id)
        session.commit()
    return ids


def test_pgvector_cosine_search_on_postgres(
    pg_session_factory: sessionmaker[Session],
) -> None:
    workspace_id, source_id = _seed(pg_session_factory)
    store = PgVectorStore(pg_session_factory, DeterministicEmbeddingClient())
    store.index(
        source_id=str(source_id),
        chunks=[
            Chunk(content="oauth2 jwt token refresh and validation", path="auth.py"),
            Chunk(content="kubernetes pod autoscaling node affinity", path="k8s.py"),
            Chunk(content="postgres connection pooling transactions", path="db.py"),
        ],
    )
    hits = store.search(
        "validate a jwt token for oauth", KnowledgeScope(workspace_id=workspace_id), k=2
    )
    assert hits
    assert hits[0].path == "auth.py"


def test_bm25_candidate_rescore_on_postgres(
    pg_session_factory: sessionmaker[Session],
) -> None:
    workspace_id, source_id = _seed(pg_session_factory)
    PgVectorStore(pg_session_factory, DeterministicEmbeddingClient()).index(
        source_id=str(source_id),
        chunks=[
            Chunk(content="retry retry timeout backoff helper", path="retry.py"),
            Chunk(content="single retry mention otherwise unrelated", path="misc.py"),
            Chunk(content="completely different subject", path="other.py"),
        ],
    )
    hits = Bm25Store(pg_session_factory).search(
        "retry", KnowledgeScope(workspace_id=workspace_id), k=5
    )
    assert hits
    assert hits[0].path == "retry.py"

    # Indexing maintained the BM25 statistics in the same transaction.
    with pg_session_factory() as session:
        totals = session.scalar(
            select(RetrievalWorkspaceStat).where(
                RetrievalWorkspaceStat.workspace_id == workspace_id
            )
        )
        assert totals is not None
        assert totals.chunk_count == 3
        retry_df = session.scalar(
            select(RetrievalTermStat.df).where(
                RetrievalTermStat.workspace_id == workspace_id,
                RetrievalTermStat.term == "retry",
            )
        )
        assert retry_df == 2


def test_bm25_or_query_keeps_recall_on_postgres(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # The old plainto_tsquery ANDed terms: "retry absentterm" matched nothing.
    # The OR tsquery keeps the partial match (BM25 recall, spec J §2.5).
    workspace_id, source_id = _seed(pg_session_factory)
    PgVectorStore(pg_session_factory, DeterministicEmbeddingClient()).index(
        source_id=str(source_id),
        chunks=[
            Chunk(content="retry timeout backoff helper", path="retry.py"),
            Chunk(content="completely different subject", path="other.py"),
        ],
    )
    hits = Bm25Store(pg_session_factory).search(
        "retry absentterm", KnowledgeScope(workspace_id=workspace_id), k=5
    )
    assert [h.path for h in hits] == ["retry.py"]


def test_bm25_candidate_cut_breaks_ties_on_a_stable_key(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # Spec J §2.4.1 D-d: 250 equal-score chunks overflow the 200-row candidate
    # cut. Inserted in reverse key order, so without the (source, path, line)
    # tie-break the cut keeps whatever the scan meets first.
    workspace_id, source_id = _seed(pg_session_factory)
    PgVectorStore(pg_session_factory, None).index(
        source_id=str(source_id),
        chunks=[
            Chunk(content="tiebreak" + " " * (i + 1) + "token", path=f"p{i:03d}.md")
            for i in reversed(range(250))
        ],
    )
    scope = KnowledgeScope(workspace_id=workspace_id)
    first = Bm25Store(pg_session_factory).search("tiebreak token", scope, k=10)
    second = Bm25Store(pg_session_factory).search("tiebreak token", scope, k=10)
    assert len({h.score for h in first}) == 1  # truly tied
    assert [h.path for h in first] == [h.path for h in second]
    assert [h.path for h in first] == [f"p{i:03d}.md" for i in range(10)]


def _two_sources(factory: sessionmaker[Session], chunk: Callable[[int], Chunk]) -> uuid.UUID:
    """350 chunks in one workspace: 0-99 in a source whose id sorts last, 100-349 first.

    Source ids are random per ingest, so a fresh index of the same corpus can
    order its sources either way; a cut ordered by source id here keeps the
    chunks numbered from 100 and loses 0-99.
    """
    workspace_id, _ = _seed(factory)
    late, early = uuid.UUID(int=1), uuid.UUID(int=2**128 - 1)
    with factory() as session:
        for source_id, name in ((early, "early"), (late, "late")):
            session.add(
                KnowledgeSource(
                    id=source_id, workspace_id=workspace_id, kind="repo", name=name, uri=name
                )
            )
        session.commit()
    store = PgVectorStore(factory, None)
    for source_id, numbers in ((early, range(100)), (late, range(100, 350))):
        store.index(source_id=str(source_id), chunks=[chunk(i) for i in numbers])
    return workspace_id


def test_bm25_candidate_cut_never_breaks_ties_on_a_random_source_id(
    pg_session_factory: sessionmaker[Session],
) -> None:
    workspace_id = _two_sources(
        pg_session_factory,
        lambda i: Chunk(content="tiebreak" + " " * (i + 1) + "token", path=f"p{i:03d}.md"),
    )
    scope = KnowledgeScope(workspace_id=workspace_id)
    hits = Bm25Store(pg_session_factory).search("tiebreak token", scope, k=10)
    assert len({h.score for h in hits}) == 1  # truly tied
    assert [h.path for h in hits] == [f"p{i:03d}.md" for i in range(10)]


def test_bm25_symbol_cut_never_breaks_ties_on_a_random_source_id(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # #267's second cut: 350 tied definitions of LedgerStore, all below the
    # 205 users that fill the ts_rank_cd cut, so only the symbol cut adds them.
    workspace_id = _two_sources(
        pg_session_factory,
        lambda i: Chunk(
            content="class LedgerStore:" + " " * (i + 1) + "pass",
            path=f"d{i:03d}.py",
            symbol="LedgerStore",
        ),
    )
    with pg_session_factory() as session:
        source_id = session.scalar(
            select(KnowledgeSource.id).where(
                KnowledgeSource.workspace_id == workspace_id, KnowledgeSource.name == "api"
            )
        )
    PgVectorStore(pg_session_factory, None).index(
        source_id=str(source_id),
        chunks=[
            Chunk(content=f"store = LedgerStore() and LedgerStore {i}", path=f"use{i}.py")
            for i in range(205)
        ],
    )
    scope = KnowledgeScope(workspace_id=workspace_id)
    hits = Bm25Store(pg_session_factory).search("LedgerStore", scope, k=10)
    assert len({h.score for h in hits}) == 1  # truly tied definitions
    assert [h.path for h in hits] == [f"d{i:03d}.py" for i in range(10)]


_PARITY_CORPUS = [
    Chunk(content="retry retry retry timeout backoff helper", path="retry.py"),
    Chunk(content="timeout timeout configuration network calls retry", path="timeouts.py"),
    Chunk(content="single retry mention among unrelated words timeout note", path="misc.py"),
    Chunk(content="database connection pooling transactions postgres", path="db.py"),
    Chunk(content="oauth token validation expiry refresh flow", path="auth.py"),
    Chunk(
        content=(
            "retry once inside a much longer document about scheduling workers "
            "queues leases heartbeats metrics tracing logging config rollout"
        ),
        path="long.py",
    ),
]


def _seed_sqlite(
    corpus: list[Chunk] | None = None,
) -> tuple[sessionmaker[Session], uuid.UUID, uuid.UUID]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    ids = _seed(factory)
    PgVectorStore(factory, DeterministicEmbeddingClient()).index(
        source_id=str(ids[1]), chunks=corpus if corpus is not None else _PARITY_CORPUS
    )
    return factory, ids[0], ids[1]


def _assert_parity(
    pg_factory: sessionmaker[Session],
    corpus: list[Chunk],
    queries: list[tuple[str, bool]],
) -> None:
    """Index ``corpus`` on both dialects; assert identical ordered hits.

    ``queries`` pairs each query with whether a match is expected (SQLite
    must be non-empty then, so parity cannot pass vacuously on ``[] == []``).
    Chunk ids are random UUIDs per database, so ordered paths are the id
    proxy (paths are unique per corpus).
    """
    pg_workspace_id, pg_source_id = _seed(pg_factory)
    PgVectorStore(pg_factory, DeterministicEmbeddingClient()).index(
        source_id=str(pg_source_id), chunks=corpus
    )
    sqlite_factory, sqlite_workspace_id, _ = _seed_sqlite(corpus)
    for query, expect_match in queries:
        pg_hits = Bm25Store(pg_factory).search(
            query, KnowledgeScope(workspace_id=pg_workspace_id), k=10
        )
        sqlite_hits = Bm25Store(sqlite_factory).search(
            query, KnowledgeScope(workspace_id=sqlite_workspace_id), k=10
        )
        if expect_match:
            assert sqlite_hits, f"SQLite unexpectedly empty for {query!r}"
        assert [h.path for h in pg_hits] == [h.path for h in sqlite_hits], query
        assert [h.score for h in pg_hits] == pytest.approx([h.score for h in sqlite_hits]), query


def test_sqlite_and_postgres_produce_identical_bm25_ranking(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # Spec J §2.5 / ADR-0017: one shared bm25_score + shared statistics means
    # both dialects rank the same corpus identically — order AND scores.
    pg_workspace_id, pg_source_id = _seed(pg_session_factory)
    PgVectorStore(pg_session_factory, DeterministicEmbeddingClient()).index(
        source_id=str(pg_source_id), chunks=_PARITY_CORPUS
    )
    sqlite_factory, sqlite_workspace_id, _ = _seed_sqlite()

    for query in ("retry timeout", "retry", "timeout database", "oauth token"):
        pg_hits = Bm25Store(pg_session_factory).search(
            query, KnowledgeScope(workspace_id=pg_workspace_id), k=10
        )
        sqlite_hits = Bm25Store(sqlite_factory).search(
            query, KnowledgeScope(workspace_id=sqlite_workspace_id), k=10
        )
        assert [h.path for h in pg_hits] == [h.path for h in sqlite_hits], query
        assert [h.score for h in pg_hits] == pytest.approx([h.score for h in sqlite_hits]), query


def test_parity_dotted_names_and_identifiers(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # The old 'english' tsv kept ``self.retry`` / ``obj.compute_rrf_score``
    # as single lexemes the tokeniser never emits, so Postgres never made
    # those chunks candidates (SQLite found them). Separate corpus: growing
    # _PARITY_CORPUS would change its statistics for the existing queries.
    corpus = [
        Chunk(content="call self.retry() on failure", path="task.py"),
        Chunk(content="retry the operation after a delay", path="helper.py"),
        Chunk(content="x = obj.compute_rrf_score(y)", path="calc.py"),
        Chunk(content="unrelated database pooling notes", path="db.py"),
    ]
    _assert_parity(
        pg_session_factory,
        corpus,
        [("retry", True), ("compute_rrf_score", True), ("self retry", True)],
    )


def test_parity_accented_words(pg_session_factory: sessionmaker[Session]) -> None:
    # #835: "café" was searched as "caf", "İ" lower-cases to two characters.
    corpus = [
        Chunk(content="le café est ouvert", path="cafe.md"),
        Chunk(content="caf naming of the r sum module", path="caf.md"),
        Chunk(content="İstanbul office", path="office.md"),
    ]
    workspace_id, source_id = _seed(pg_session_factory)
    PgVectorStore(pg_session_factory, DeterministicEmbeddingClient()).index(
        source_id=str(source_id), chunks=corpus
    )
    hits = Bm25Store(pg_session_factory).search("café", KnowledgeScope(workspace_id=workspace_id))
    assert [hit.path for hit in hits] == ["cafe.md"]
    _assert_parity(pg_session_factory, corpus, [("café", True), ("İstanbul", True)])


def test_parity_symbol_definition_outranks_its_users(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # #267: the definition boost reads the stored symbol, on both dialects.
    body = " ".join(f"step_{i} returns value" for i in range(60))
    corpus = [
        Chunk(content=f"class LedgerStore: {body}", path="stores.py", symbol="LedgerStore"),
        Chunk(content="store = LedgerStore() LedgerStore", path="test_a.py", symbol="test_a"),
        Chunk(content="LedgerStore LedgerStore LedgerStore", path="test_b.py"),
    ]
    _assert_parity(pg_session_factory, corpus, [("LedgerStore", True), ("ledgerstore", True)])
    sqlite_factory, workspace_id, _ = _seed_sqlite(corpus)
    hits = Bm25Store(sqlite_factory).search(
        "LedgerStore", KnowledgeScope(workspace_id=workspace_id), k=10
    )
    assert hits[0].path == "stores.py"


def test_parity_file_paths(pg_session_factory: sessionmaker[Session]) -> None:
    corpus = [
        Chunk(content="see src/scf/retry_helper.py for details", path="guide.md"),
        Chunk(content="the retry helper module overview", path="overview.md"),
        Chunk(content="nothing relevant in this chunk", path="other.md"),
    ]
    _assert_parity(
        pg_session_factory,
        corpus,
        [("retry_helper", True), ("scf retry_helper", True), ("retry", True)],
    )


def test_parity_stopword_queries(pg_session_factory: sessionmaker[Session]) -> None:
    corpus = [
        Chunk(content="the retry and the timeout helper", path="retry.py"),
        Chunk(content="of the and to in on at by", path="stopwords.py"),
        Chunk(content="plain database content chunk", path="db.py"),
    ]
    _assert_parity(
        pg_session_factory,
        corpus,
        [("the retry", True), ("the and of", False), ("the", False)],
    )


def test_parity_stem_flood_does_not_drown_exact_match(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # More flood chunks than the 200-candidate pool: under the old stemmed
    # tsquery they all matched "running", scored 0 in the rescore, and the
    # exact chunk fell out of the pool. Distinct contents (the indexer
    # dedups by content hash).
    from scf_knowledge.stores import _BM25_CANDIDATE_LIMIT

    corpus = [
        Chunk(
            content=f"run runs runner ran sprint{i} jog{i} dash{i}",
            path=f"flood{i}.py",
        )
        for i in range(_BM25_CANDIDATE_LIMIT + 5)
    ]
    corpus.append(Chunk(content="running the scheduler loop now", path="sched.py"))
    _assert_parity(pg_session_factory, corpus, [("running", True)])


def test_english_stopwords_match_postgres_english_config(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # Provenance guard for the shared stopword list: every entry is a
    # stopword of the Postgres 'english' config (empty tsvector), so the
    # list is the tsearch stop list, not an invented one.
    from scf_knowledge.text import ENGLISH_STOPWORDS

    with pg_session_factory() as session:
        for word in sorted(ENGLISH_STOPWORDS):
            vector = session.scalar(text("SELECT to_tsvector('english', :w)::text"), {"w": word})
            assert vector == "", word


def test_bm25_uses_workspace_wide_maintained_statistics_postgres(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # Item 11, Postgres half: scores come from the maintained workspace-wide
    # statistics even when the scope narrows to one of two sources.
    from scf_knowledge.stores import bm25_score
    from scf_knowledge.text import chunk_tokens

    workspace_id, source_a = _seed(pg_session_factory)
    with pg_session_factory() as session:
        source_b_row = KnowledgeSource(
            workspace_id=workspace_id,
            kind="repo",
            name="api",
            uri="github.com/org/other",
        )
        session.add(source_b_row)
        session.flush()
        source_b = source_b_row.id
        session.commit()

    store = PgVectorStore(pg_session_factory, None)
    contents_a = ["retry retry timeout backoff", "single retry mention here"]
    contents_b = ["retry in another source entirely", "unrelated words only here now"]
    store.index(
        source_id=str(source_a),
        chunks=[Chunk(content=c, path=f"a{i}.py") for i, c in enumerate(contents_a)],
    )
    store.index(
        source_id=str(source_b),
        chunks=[Chunk(content=c, path=f"b{i}.py") for i, c in enumerate(contents_b)],
    )

    all_docs = [chunk_tokens(c, f"a{i}.py") for i, c in enumerate(contents_a)] + [
        chunk_tokens(c, f"b{i}.py") for i, c in enumerate(contents_b)
    ]
    df_ws = {"retry": sum(1 for d in all_docs if "retry" in set(d))}
    n_ws = len(all_docs)
    avg_ws = sum(len(d) for d in all_docs) / n_ws

    hits = Bm25Store(pg_session_factory).search(
        "retry",
        KnowledgeScope(workspace_id=workspace_id, repos=["github.com/org/api"]),
        k=10,
    )
    assert {h.path for h in hits} == {"a0.py", "a1.py"}
    by_path = {f"a{i}.py": c for i, c in enumerate(contents_a)}
    for hit in hits:
        doc = chunk_tokens(by_path[hit.path or ""], hit.path)
        expected = bm25_score(["retry"], doc, df_ws, n_ws, avg_ws)
        assert hit.score == pytest.approx(expected)


def test_concurrent_indexers_do_not_lose_statistic_updates(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # Item 5: two sessions indexing into one workspace concurrently. The
    # additive upserts must land every increment: shared-term df counts all
    # three chunks and the corpus totals count all three chunks.
    import threading

    workspace_id, source_a = _seed(pg_session_factory)
    with pg_session_factory() as session:
        source_b_row = KnowledgeSource(
            workspace_id=workspace_id,
            kind="repo",
            name="api-b",
            uri="github.com/org/api-b",
        )
        session.add(source_b_row)
        session.flush()
        source_b = source_b_row.id
        session.commit()

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def _index(source_id: uuid.UUID, chunks: list[Chunk]) -> None:
        try:
            barrier.wait(timeout=10)
            PgVectorStore(pg_session_factory, None).index(source_id=str(source_id), chunks=chunks)
        except BaseException as exc:  # collected and asserted below
            errors.append(exc)

    threads = [
        threading.Thread(
            target=_index,
            args=(
                source_a,
                [
                    Chunk(content="retry alpha shared", path="a1.py"),
                    Chunk(content="retry beta shared", path="a2.py"),
                ],
            ),
        ),
        threading.Thread(
            target=_index,
            args=(source_b, [Chunk(content="retry gamma shared", path="b1.py")]),
        ),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []

    with pg_session_factory() as session:
        totals = session.scalar(
            select(RetrievalWorkspaceStat).where(
                RetrievalWorkspaceStat.workspace_id == workspace_id
            )
        )
        assert totals is not None
        assert totals.chunk_count == 3
        # Three words of content plus the path's two segments (a1, py) each.
        assert totals.total_tokens == 15
        retry_df = session.scalar(
            select(RetrievalTermStat.df).where(
                RetrievalTermStat.workspace_id == workspace_id,
                RetrievalTermStat.term == "retry",
            )
        )
        assert retry_df == 3
        chunk_rows = session.scalar(
            text("SELECT count(*) FROM retrieval_chunk WHERE workspace_id = :ws"),
            {"ws": workspace_id},
        )
        assert chunk_rows == 3


def test_migration_backfills_bm25_stats_for_existing_chunks(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Upgrade a scratch database only to 0041, drop token_count + the stats
    # tables to stand in for a pre-0042 deployment schema (the metadata
    # baseline provisions them early on a fresh chain), insert chunks with
    # pre-J hash vectors, then upgrade to head: 0042 must backfill token
    # counts, document frequencies, corpus totals and (on Postgres) the
    # 'simple' tsv, and NULL the old hash vectors.
    from alembic import command

    from scf_db.migration_utils import build_alembic_config

    def tokenize(content: str) -> list[str]:
        # 0042's frozen copy: content only, identifiers whole (#525 came later).
        return re.findall(r"[a-z0-9_]+", content.lower())

    base_url = make_url(postgres_url)
    scratch_name = f"forge_bm25_{uuid.uuid4().hex[:12]}"
    admin = create_engine(base_url, isolation_level="AUTOCOMMIT", future=True)
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{scratch_name}"'))
    finally:
        admin.dispose()

    scratch_url = base_url.set(database=scratch_name).render_as_string(hide_password=False)
    monkeypatch.setenv("SCF_DATABASE_URL", scratch_url)
    cfg = build_alembic_config(scratch_url)

    workspace_id = uuid.uuid4()
    source_id = uuid.uuid4()
    contents = {
        "retry.py": "retry retry timeout backoff",
        "misc.py": "single retry mention",
        "other.py": "unrelated words entirely",
        # Item 3: a term longer than VARCHAR(255) aborted the old backfill
        # with StringDataRightTruncation (this repo's own design-system.html
        # has a 269-char token).
        "blob.txt": "retry " + "a" * 300,
    }
    fake_vector = "[" + ",".join(["0.0"] * 1536) + "]"
    try:
        command.upgrade(cfg, "0041_world_model")
        engine = create_engine(scratch_url, future=True)
        try:
            with engine.begin() as conn:
                # Exercise the real add-column path: the metadata baseline
                # provisions token_count + the stats tables ahead of 0042 on
                # a fresh chain, so drop them to stand in for a genuinely
                # pre-0042 deployment schema.
                conn.execute(text("ALTER TABLE retrieval_chunk DROP COLUMN IF EXISTS token_count"))
                conn.execute(text("DROP TABLE IF EXISTS retrieval_term_stats"))
                conn.execute(text("DROP TABLE IF EXISTS retrieval_workspace_stats"))
                conn.execute(
                    text(
                        "INSERT INTO workspace (id, name, slug, settings) "
                        "VALUES (:id, 'Acme', :slug, '{}')"
                    ),
                    {"id": workspace_id, "slug": f"acme-{workspace_id.hex[:8]}"},
                )
                conn.execute(
                    text(
                        "INSERT INTO knowledge_source "
                        "(id, workspace_id, kind, name, uri, sync_mode, config) "
                        "VALUES (:id, :ws, 'repo', 'api', 'github.com/org/api', "
                        "'full', '{}')"
                    ),
                    {"id": source_id, "ws": workspace_id},
                )
                for path, content in contents.items():
                    conn.execute(
                        text(
                            "INSERT INTO retrieval_chunk "
                            "(id, workspace_id, knowledge_source_id, chunk_type, "
                            "weight, content, path, content_hash, metadata, "
                            "embedding) VALUES (:id, :ws, :src, 'code', 1.0, "
                            ":content, :path, :hash, '{}', CAST(:emb AS vector))"
                        ),
                        {
                            "id": uuid.uuid4(),
                            "ws": workspace_id,
                            "src": source_id,
                            "content": content,
                            "path": path,
                            "hash": f"hash-{path}",
                            # A pre-J (hash-embedder) vector: 0042 must NULL it.
                            "emb": fake_vector,
                        },
                    )

            command.upgrade(cfg, "head")

            with engine.connect() as conn:
                token_counts = dict(
                    conn.execute(text("SELECT path, token_count FROM retrieval_chunk")).all()
                )
                assert token_counts == {
                    path: len(tokenize(content)) for path, content in contents.items()
                }

                totals = conn.execute(
                    text(
                        "SELECT chunk_count, total_tokens FROM "
                        "retrieval_workspace_stats WHERE workspace_id = :ws"
                    ),
                    {"ws": workspace_id},
                ).one()
                assert totals.chunk_count == len(contents)
                assert totals.total_tokens == sum(len(tokenize(c)) for c in contents.values())

                retry_df = conn.execute(
                    text(
                        "SELECT df FROM retrieval_term_stats "
                        "WHERE workspace_id = :ws AND term = 'retry'"
                    ),
                    {"ws": workspace_id},
                ).scalar()
                assert retry_df == 3  # retry.py, misc.py, blob.txt

                # Item 3: the 300-char token counts toward token_count (above)
                # but no term row may exceed the VARCHAR(255) column width.
                long_terms = conn.execute(
                    text("SELECT count(*) FROM retrieval_term_stats WHERE length(term) > 255")
                ).scalar()
                assert long_terms == 0

                missing_tsv = conn.execute(
                    text("SELECT count(*) FROM retrieval_chunk WHERE tsv IS NULL")
                ).scalar()
                assert missing_tsv == 0

                # The backfilled tsv is the 'simple' token vector: it matches
                # a 'simple' tsquery for the exact token.
                simple_match = conn.execute(
                    text(
                        "SELECT count(*) FROM retrieval_chunk "
                        "WHERE tsv @@ to_tsquery('simple', 'retry')"
                    )
                ).scalar()
                assert simple_match == 3

                # Item 2: pre-0042 (hash-embedder) vectors are NULLed in the
                # add-column branch, to be re-embedded on the next sync.
                surviving_vectors = conn.execute(
                    text("SELECT count(*) FROM retrieval_chunk WHERE embedding IS NOT NULL")
                ).scalar()
                assert surviving_vectors == 0

            # Downgrade removes exactly what 0042 introduced.
            command.downgrade(cfg, "0041_world_model")
            inspector = inspect(engine)
            assert "retrieval_term_stats" not in inspector.get_table_names()
            assert "retrieval_workspace_stats" not in inspector.get_table_names()
            chunk_columns = {c["name"] for c in inspector.get_columns("retrieval_chunk")}
            assert "token_count" not in chunk_columns
        finally:
            engine.dispose()
    finally:
        teardown = create_engine(base_url, isolation_level="AUTOCOMMIT", future=True)
        try:
            with teardown.connect() as conn:
                conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :n AND pid <> pg_backend_pid()"
                    ),
                    {"n": scratch_name},
                )
                conn.execute(text(f'DROP DATABASE IF EXISTS "{scratch_name}"'))
        finally:
            teardown.dispose()


def test_parity_snake_case_flood_keeps_exact_tokens(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # A text-search parser splits ``retry_count`` at the underscore, so every
    # flood chunk below matched ``retry`` and the exact chunk fell out of the
    # 200-candidate pool on Postgres. Lexemes are now the tokens themselves.
    from scf_knowledge.stores import _BM25_CANDIDATE_LIMIT

    corpus = [
        Chunk(
            content=f"self.retry_count{i} = retry_limit + retry_delay - retry_backoff",
            path=f"flood{i}.py",
        )
        for i in range(_BM25_CANDIDATE_LIMIT + 5)
    ]
    corpus.append(Chunk(content="on failure call retry once from the scheduler", path="exact.py"))
    _assert_parity(pg_session_factory, corpus, [("retry", True), ("retry_limit", True)])


def test_parity_symbol_definition_survives_a_candidate_flood(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # #267 review: the definition names its symbol once, so ``ts_rank_cd``
    # ranks it below every chunk that uses the name twice; the boost must
    # still reach it on Postgres when more than 200 such chunks exist.
    from scf_knowledge.stores import _BM25_CANDIDATE_LIMIT

    body = " ".join(f"step_{i} returns value" for i in range(60))
    corpus = [
        Chunk(content=f"store = LedgerStore() and LedgerStore {i}", path=f"use{i}.py")
        for i in range(_BM25_CANDIDATE_LIMIT + 5)
    ]
    corpus.append(
        Chunk(content=f"class LedgerStore: {body}", path="stores.py", symbol="LedgerStore")
    )
    _assert_parity(pg_session_factory, corpus, [("LedgerStore", True)])
    sqlite_factory, workspace_id, _ = _seed_sqlite(corpus)
    hits = Bm25Store(sqlite_factory).search(
        "LedgerStore", KnowledgeScope(workspace_id=workspace_id), k=10
    )
    assert hits[0].path == "stores.py"


def test_a_file_name_query_survives_a_common_extension_flood(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # #564: ``ts_rank_cd`` has no IDF, so 300 chunks dense in the common ``cs``
    # filled the candidate pool and the named file never reached the rescore.
    # The target carries no symbol, so only the candidate query can find it.
    from scf_knowledge.stores import _BM25_CANDIDATE_LIMIT

    cs_notes = " ".join(f"see Filler{j}.cs" for j in range(30))
    corpus = [
        Chunk(content=f"// {cs_notes}\nclass Filler{i} {{ }}", path=f"src/Filler{i}.cs")
        for i in range(_BM25_CANDIDATE_LIMIT + 100)
    ]
    corpus.append(
        Chunk(
            content="public sealed class WidgetFactoryBuilder\n{\n    int Build() => 1;\n}",
            path="src/WidgetFactoryBuilder.cs",
        )
    )
    _assert_parity(pg_session_factory, corpus, [("WidgetFactoryBuilder.cs", True)])
    sqlite_factory, workspace_id, _ = _seed_sqlite(corpus)
    hits = Bm25Store(sqlite_factory).search(
        "WidgetFactoryBuilder.cs", KnowledgeScope(workspace_id=workspace_id), k=10
    )
    assert "src/WidgetFactoryBuilder.cs" in [h.path for h in hits[:3]]


def test_parity_identifiers_with_edge_underscores_and_long_tokens(
    pg_session_factory: sessionmaker[Session],
) -> None:
    long_token = "q" * 2100
    corpus = [
        Chunk(content="__all__ = ['search']", path="mod/__init__.py"),
        Chunk(content="for _ in range(3): pass", path="loop.py"),
        Chunk(content="retry_count = 3", path="worker.py"),
        Chunk(content="retry count is three", path="prose.md"),
        Chunk(content=f"blob = {long_token}", path="blob.py"),
    ]
    _assert_parity(
        pg_session_factory,
        corpus,
        [
            ("__all__", True),
            ("_", True),
            ("retry_count", True),
            (long_token, True),
            ("all", False),
        ],
    )


def test_parity_holds_for_queries_beyond_the_term_cap(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # Postgres evaluates a tsquery recursively and overflowed its stack at ~15k
    # terms; both dialects keep the first MAX_QUERY_TERMS distinct terms.
    from scf_knowledge.text import MAX_QUERY_TERMS

    corpus = [
        Chunk(content="alpha retry handler", path="a.py"),
        Chunk(content="omega timeout handler", path="b.py"),
    ]
    filler = " ".join(f"t{i}" for i in range(20_000))
    _assert_parity(
        pg_session_factory,
        corpus,
        [(f"retry {filler}", True), (f"{filler} omega", False)],
    )
    assert MAX_QUERY_TERMS < 20_000


def test_rarest_terms_parity_beyond_the_term_cap(
    pg_session_factory: sessionmaker[Session],
) -> None:
    from scf_knowledge.text import MAX_QUERY_TERMS

    common = [f"c{i}" for i in range(MAX_QUERY_TERMS + 4)]
    corpus = [
        *(Chunk(content=" ".join(common), path=f"common{i}.py") for i in range(3)),
        Chunk(content="zebra crossing", path="rare.py"),
    ]
    _assert_parity(pg_session_factory, corpus, [(" ".join([*common, "zebra"]), True)])


def test_search_runs_under_a_local_statement_timeout(
    pg_engine, pg_session_factory: sessionmaker[Session]
) -> None:
    workspace_id, source_id = _seed(pg_session_factory)
    embedder = DeterministicEmbeddingClient()
    PgVectorStore(pg_session_factory, embedder).index(
        source_id=str(source_id), chunks=[Chunk(content="retry helper", path="retry.py")]
    )
    scope = KnowledgeScope(workspace_id=workspace_id)
    issued: list[tuple[str, object]] = []

    def _record(_conn, _cursor, statement, parameters, *_args) -> None:
        issued.append((statement, parameters))

    event.listen(pg_engine, "before_cursor_execute", _record)
    try:
        assert Bm25Store(pg_session_factory, search_timeout_ms=2500).search("retry", scope)
        before = len(issued)
        PgVectorStore(pg_session_factory, embedder, search_timeout_ms=2500).search("retry", scope)
    finally:
        event.remove(pg_engine, "before_cursor_execute", _record)
    # Each search opens its transaction with the limit, before any query.
    limit = ("SELECT set_config('statement_timeout', %(ms)s, true)", {"ms": "2500"})
    assert issued[0] == issued[before] == limit
    assert issued.count(limit) == 2


def test_a_search_past_its_timeout_raises_and_leaves_no_limit_behind(
    pg_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace_id, _ = _seed(pg_session_factory)
    with pg_session_factory() as session:
        default = session.scalar(text("SHOW statement_timeout"))

    def _slow_stats(session: Session, *_args: object) -> None:
        session.execute(text("SELECT pg_sleep(2)"))

    monkeypatch.setattr(Bm25Store, "_load_stats", staticmethod(_slow_stats))
    with pytest.raises(SearchTimeoutError, match="longer than 50 ms"):
        Bm25Store(pg_session_factory, search_timeout_ms=50).search(
            "retry", KnowledgeScope(workspace_id=workspace_id)
        )
    with pg_session_factory() as session:
        assert session.scalar(text("SHOW statement_timeout")) == default


def test_concurrent_stat_upserts_add_up(pg_session_factory: sessionmaker[Session]) -> None:
    # Forced interleaving: session A holds an uncommitted increment while
    # session B increments the same term and blocks on the row lock. A
    # read-modify-write would lose one; the additive upsert cannot.
    import threading

    from scf_knowledge.stores import _bump_term_stats, _bump_workspace_stat

    workspace_id, _ = _seed(pg_session_factory)
    first = pg_session_factory()
    _bump_term_stats(first, workspace_id, Counter({"retry": 1}), sign=+1)
    _bump_workspace_stat(first, workspace_id, chunks_delta=1, tokens_delta=5)

    def second() -> None:
        with pg_session_factory() as session:
            _bump_term_stats(session, workspace_id, Counter({"retry": 1}), sign=+1)
            _bump_workspace_stat(session, workspace_id, chunks_delta=1, tokens_delta=7)
            session.commit()

    thread = threading.Thread(target=second)
    thread.start()
    thread.join(timeout=1.0)
    assert thread.is_alive(), "second writer should wait on the first's row lock"
    first.commit()
    first.close()
    thread.join(timeout=10)
    assert not thread.is_alive()

    with pg_session_factory() as session:
        df = session.scalar(
            select(RetrievalTermStat.df).where(
                RetrievalTermStat.workspace_id == workspace_id, RetrievalTermStat.term == "retry"
            )
        )
        totals = session.scalar(
            select(RetrievalWorkspaceStat).where(
                RetrievalWorkspaceStat.workspace_id == workspace_id
            )
        )
    assert df == 2
    assert totals is not None
    assert (totals.chunk_count, totals.total_tokens) == (2, 12)


def test_a_nul_chunk_fails_only_its_own_batch_on_postgres(
    pg_session_factory: sessionmaker[Session],
) -> None:
    # Postgres refuses NUL in a text column (#517): the batch holding it is
    # reported in errors and every other batch is committed.
    _, source_id = _seed(pg_session_factory)
    chunks = [Chunk(content=f"chunk {i} body", path=f"f{i:03}.md") for i in range(300)]
    chunks[0] = Chunk(content="bad \x00 byte", path="f000.md")

    result = PgVectorStore(pg_session_factory, None).index(str(source_id), chunks)

    with pg_session_factory() as session:
        paths = set(
            session.scalars(
                select(RetrievalChunk.path).where(RetrievalChunk.knowledge_source_id == source_id)
            )
        )
    assert result.errors and "f000.md" in result.errors[0]
    assert len(paths) == result.indexed > 0
    assert "f299.md" in paths and "f000.md" not in paths


def test_delete_source_takes_its_chunks_runs_and_ledger_on_postgres(
    pg_session_factory: sessionmaker[Session],
) -> None:
    """#673: the database cascades to what else names the source."""
    workspace_id, source_id = _seed(pg_session_factory)
    store = PgVectorStore(pg_session_factory, DeterministicEmbeddingClient())
    store.index(str(source_id), [Chunk(content=f"retry {i}", path=f"{i}.py") for i in range(3)])
    with pg_session_factory() as session:
        run = KnowledgeSyncRun(workspace_id=workspace_id, knowledge_source_id=source_id)
        session.add(run)
        session.flush()
        session.add(
            MCPIndexedResource(
                workspace_id=workspace_id,
                knowledge_source_id=source_id,
                connection_slug="docs",
                resource_uri="docs://a",
                last_seen_sync_run_id=run.id,
            )
        )
        session.commit()

    assert store.delete_source(str(source_id)) == 3

    with pg_session_factory() as session:
        for model in (KnowledgeSource, RetrievalChunk, KnowledgeSyncRun, MCPIndexedResource):
            assert session.scalars(select(model)).all() == [], model
        assert session.scalars(select(RetrievalTermStat)).all() == []
        totals = session.scalars(select(RetrievalWorkspaceStat)).one()
        assert (totals.chunk_count, totals.total_tokens) == (0, 0)


def _flooded(factory: sessionmaker[Session]) -> KnowledgeScope:
    """300 chunks with ``paginated`` among 1,200 that share only common words."""
    workspace_id, source_id = _seed(factory)
    PgVectorStore(factory, None).index(
        str(source_id),
        [
            Chunk(
                content=("paginated " if i % 5 == 0 else "")
                + ("hook " * (i % 3) + "user " * (i % 2) + f"data value{i}"),
                path=f"f{i}.ts",
            )
            for i in range(1_500)
        ],
    )
    return KnowledgeScope(workspace_id=workspace_id)


def test_a_common_word_does_not_make_a_search_read_every_chunk_with_it(
    pg_engine, pg_session_factory: sessionmaker[Session]
) -> None:
    """#927: ``data`` is in every chunk, so it cannot decide which ones hold ``paginated``."""
    scope = _flooded(pg_session_factory)
    ranked: list[tuple[str, dict[str, object]]] = []

    def _record(_conn, _cursor, statement, parameters, *_args) -> None:
        if "ts_rank_cd" in statement:
            ranked.append((statement, parameters))

    event.listen(pg_engine, "before_cursor_execute", _record)
    try:
        hits = Bm25Store(pg_session_factory).search("fetch paginated data", scope)
    finally:
        event.remove(pg_engine, "before_cursor_execute", _record)

    assert len(hits) == 10 and all("paginated" in hit.content for hit in hits)
    with pg_engine.connect() as conn:
        read = 0
        for statement, parameters in ranked:
            plan = conn.exec_driver_sql(f"EXPLAIN (ANALYZE) {statement}", parameters)
            lines = [row[0] for row in plan if " on retrieval_chunk" in row[0]]
            read += int(float(re.findall(r"rows=([\d.]+) loops", lines[0])[0]))
    assert read == 300


@pytest.mark.parametrize(
    "query",
    ["paginated data", "hook data", "user hook data", "data", "value7 data", "user absent hook"],
)
def test_leaving_common_words_for_last_gives_the_same_candidates(
    pg_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    scope = _flooded(pg_session_factory)
    quick = Bm25Store(pg_session_factory).search(query, scope, k=200)
    monkeypatch.setattr(stores, "_rarest_first", lambda idf, _df: [(list(idf), 0.0)])
    assert quick == Bm25Store(pg_session_factory).search(query, scope, k=200)
    assert quick


def test_rebuild_lets_writers_in_and_counts_what_they_write(
    pg_engine, pg_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#930: a chunk indexed or deleted while the rebuild runs neither waits nor is miscounted."""
    workspace_id, source_id = _seed(pg_session_factory)
    PgVectorStore(pg_session_factory, None).index(
        str(source_id),
        [Chunk(content=f"retry shared word{i}", path=f"f{i}.py") for i in range(6)],
    )
    with pg_session_factory() as session:
        session.execute(text("UPDATE retrieval_term_stats SET df = 40 WHERE term = 'retry'"))
        session.execute(text("UPDATE retrieval_term_stats SET df = 3 WHERE term = 'shared'"))
        session.execute(text("UPDATE retrieval_workspace_stats SET chunk_count = 9"))
        session.execute(text("UPDATE retrieval_chunk SET token_count = 0, tsv = NULL"))
        session.add(RetrievalTermStat(workspace_id=workspace_id, term="phantom", df=7))
        session.commit()

    options = f"{pg_engine.url.query['options']} -c lock_timeout=2000"
    impatient = create_engine(pg_engine.url.update_query_dict({"options": options}))
    writer = PgVectorStore(create_session_factory(impatient), None)
    pages = 0

    def _tokens(content: str, path: str | None) -> list[str]:
        nonlocal pages
        pages += 1
        if pages == 4:  # part-way: some chunks are already corrected, some not yet read
            monkeypatch.setattr(stores, "chunk_tokens", chunk_tokens)
            writer.index(str(source_id), [Chunk(content="retry shared fresh", path="new.py")])
            assert writer.delete_source_paths(str(source_id), ["f0.py", "f5.py"]) == 2
        return chunk_tokens(content, path)

    monkeypatch.setattr(stores, "_REBUILD_PAGE", 1)
    monkeypatch.setattr(stores, "chunk_tokens", _tokens)
    try:
        assert rebuild_bm25_stats(pg_session_factory, workspace_id) == 6
    finally:
        impatient.dispose()

    with pg_session_factory() as session:
        chunks = session.scalars(select(RetrievalChunk)).all()
        assert {c.path for c in chunks} == {"f1.py", "f2.py", "f3.py", "f4.py", "new.py"}
        tokens = {c.path: chunk_tokens(c.content, c.path) for c in chunks}
        assert {c.path: c.token_count for c in chunks} == {p: len(t) for p, t in tokens.items()}
        assert session.scalar(text("SELECT count(*) FROM retrieval_chunk WHERE tsv IS NULL")) == 0
        df = {row.term: row.df for row in session.scalars(select(RetrievalTermStat))}
        assert df == Counter(term for t in tokens.values() for term in set(t))
        totals = session.scalars(select(RetrievalWorkspaceStat)).one()
        assert (totals.chunk_count, totals.total_tokens) == (5, sum(map(len, tokens.values())))
