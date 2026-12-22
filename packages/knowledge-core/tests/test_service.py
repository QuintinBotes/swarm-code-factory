"""End-to-end tests for ``scf_knowledge.service.KnowledgeService`` (Task 1.3).

This is the proof of the RAG spine: index a tiny repository, then ``search``
chains semantic (pgvector) + keyword (BM25) -> RRF fusion (k=60) -> reranking ->
attributed top-k. Assertions:

* the service structurally satisfies the frozen ``KnowledgeStore`` Protocol;
* an end-to-end search on an indexed repo returns attributed, reranked chunks;
* the hybrid pipeline recovers an exact-identifier match that pure semantic
  search dilutes (the documented reason retrieval is always hybrid);
* the reranker reorders candidates per its fixture.

Hermetic: in-memory SQLite, deterministic embedding, fixture reranker. No
network, no live services.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts.dtos import Chunk, KnowledgeScope, RetrievedChunk
from scf_contracts.enums import ChunkType
from scf_contracts.protocols import KnowledgeStore
from scf_db.base import Base
from scf_db.models import KnowledgeSource, Workspace
from scf_db.session import create_session_factory
from scf_knowledge.embeddings import DeterministicEmbeddingClient
from scf_knowledge.fusion import DEFINES_QUERY_IDENTIFIER
from scf_knowledge.reranker import FixtureRerankerClient
from scf_knowledge.service import (
    MAX_RELATED,
    TEST_PATH_WEIGHT,
    KnowledgeService,
    asks_about_tests,
    is_test_path,
)
from scf_knowledge.stores import VectorLegUnconfiguredError


@pytest.fixture
def session_factory() -> sessionmaker[Session]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return create_session_factory(engine)


@pytest.fixture
def workspace_id(session_factory: sessionmaker[Session]) -> uuid.UUID:
    with session_factory() as session:
        workspace = Workspace(name="Acme", slug="acme")
        session.add(workspace)
        session.flush()
        ws_id = workspace.id
        session.commit()
    return ws_id


def _make_source(session_factory: sessionmaker[Session], workspace_id: uuid.UUID) -> uuid.UUID:
    with session_factory() as session:
        source = KnowledgeSource(
            workspace_id=workspace_id, kind="repo", name="api", uri="github.com/org/api"
        )
        session.add(source)
        session.flush()
        src_id = source.id
        session.commit()
    return src_id


def _service(
    session_factory: sessionmaker[Session],
    *,
    reranker: FixtureRerankerClient | None = None,
) -> KnowledgeService:
    return KnowledgeService.from_session_factory(
        session_factory,
        DeterministicEmbeddingClient(dimension=512),
        reranker or FixtureRerankerClient(),
    )


REPO = [
    Chunk(content="def connect_postgres(): open a pooled database connection", path="db.py"),
    Chunk(content="def render_component(): react hooks useState useEffect lifecycle", path="ui.py"),
    Chunk(content="def schedule_pod(): kubernetes autoscaling and node affinity", path="k8s.py"),
    Chunk(content="def validate_jwt(token): verify oauth2 signature and expiry", path="auth.py"),
    Chunk(content="def train_model(): gradient descent and backpropagation", path="ml.py"),
    Chunk(content="def compute_rrf_score(rankings): reciprocal rank fusion", path="rank.py"),
]


def test_service_satisfies_knowledge_store_protocol(
    session_factory: sessionmaker[Session],
) -> None:
    assert isinstance(_service(session_factory), KnowledgeStore)


def test_end_to_end_search_returns_attributed_reranked_chunks(
    session_factory: sessionmaker[Session], workspace_id: uuid.UUID
) -> None:
    source_id = _make_source(session_factory, workspace_id)
    service = _service(session_factory)
    service.index(str(source_id), REPO)
    scope = KnowledgeScope(workspace_id=workspace_id)

    results = service.search("validate an oauth jwt token", scope, k=3)

    assert results
    assert len(results) <= 3
    assert all(isinstance(c, RetrievedChunk) for c in results)
    # Best match is the auth chunk, fully attributed.
    top = results[0]
    assert top.path == "auth.py"
    assert top.source_id == str(source_id)
    assert top.source_uri == "github.com/org/api"
    assert top.rerank_score is not None


def test_hybrid_recovers_exact_identifier_match(
    session_factory: sessionmaker[Session], workspace_id: uuid.UUID
) -> None:
    # An exact rare identifier query: the keyword (BM25) leg must surface
    # ``compute_rrf_score`` into the final results via RRF, proving hybrid wins.
    source_id = _make_source(session_factory, workspace_id)
    service = _service(session_factory)
    service.index(str(source_id), REPO)
    scope = KnowledgeScope(workspace_id=workspace_id)

    results = service.search("compute_rrf_score", scope, k=3)

    assert any(c.path == "rank.py" for c in results)


def test_reranker_reorders_per_fixture(
    session_factory: sessionmaker[Session], workspace_id: uuid.UUID
) -> None:
    source_id = _make_source(session_factory, workspace_id)
    # Fixture forces ml.py to outrank the lexically-closer auth.py for this query.
    fixture = {
        "token": {
            "def train_model(): gradient descent and backpropagation": 0.99,
            "def validate_jwt(token): verify oauth2 signature and expiry": 0.10,
        }
    }
    service = _service(session_factory, reranker=FixtureRerankerClient(fixture))
    service.index(str(source_id), REPO)
    scope = KnowledgeScope(workspace_id=workspace_id)

    results = service.search("token", scope, k=2)

    assert results[0].path == "ml.py"


def test_search_empty_index_returns_empty(
    session_factory: sessionmaker[Session], workspace_id: uuid.UUID
) -> None:
    _make_source(session_factory, workspace_id)
    service = _service(session_factory)
    scope = KnowledgeScope(workspace_id=workspace_id)
    assert service.search("anything", scope, k=5) == []


def test_index_delegates_and_is_idempotent(
    session_factory: sessionmaker[Session], workspace_id: uuid.UUID
) -> None:
    source_id = _make_source(session_factory, workspace_id)
    service = _service(session_factory)

    first = service.index(str(source_id), REPO)
    second = service.index(str(source_id), REPO)

    assert first.indexed == len(REPO)
    assert second.indexed == 0
    assert second.skipped == len(REPO)


# --------------------------------------------------------------------------- #
# Honest degradation: BM25-only + rerank off (spec J §2.5, ADR-0018)           #
# --------------------------------------------------------------------------- #


def test_configured_service_reports_both_legs(
    session_factory: sessionmaker[Session],
) -> None:
    service = _service(session_factory)
    assert service.vector_configured is True
    assert service.legs == ["bm25", "vector"]
    assert service.vector_leg == "configured"
    assert service.rerank_status == "fixture"


def test_bm25_only_service_searches_and_reports_unconfigured(
    session_factory: sessionmaker[Session], workspace_id: uuid.UUID
) -> None:
    source_id = _make_source(session_factory, workspace_id)
    service = KnowledgeService.from_session_factory(session_factory, None, None)
    assert service.vector_configured is False
    assert service.legs == ["bm25"]
    assert service.vector_leg == "unconfigured"
    assert service.rerank_status == "off"

    service.index(str(source_id), REPO)
    scope = KnowledgeScope(workspace_id=workspace_id)
    results = service.search("validate an oauth jwt token", scope, k=3)

    assert results
    assert results[0].path == "auth.py"
    # No reranker ran: the degradation is visible on every chunk.
    assert all(c.rerank_score is None for c in results)

    # The vector leg itself refuses rather than faking semantic results.
    with pytest.raises(VectorLegUnconfiguredError):
        service.retriever.semantic("jwt", scope, k=3)


def test_rerank_off_service_orders_by_weighted_rrf(
    session_factory: sessionmaker[Session], workspace_id: uuid.UUID
) -> None:
    source_id = _make_source(session_factory, workspace_id)
    service = KnowledgeService.from_session_factory(
        session_factory, DeterministicEmbeddingClient(dimension=512), None
    )
    assert service.rerank_status == "off"
    assert service.legs == ["bm25", "vector"]

    service.index(str(source_id), REPO)
    results = service.search(
        "validate an oauth jwt token", KnowledgeScope(workspace_id=workspace_id), k=3
    )
    assert results
    assert results[0].path == "auth.py"
    assert all(c.rerank_score is None for c in results)


def _bm25_service(chunks: list[Chunk]) -> tuple[KnowledgeService, KnowledgeScope]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    with factory() as session:
        workspace = Workspace(name="Acme", slug="acme")
        session.add(workspace)
        session.flush()
        source = KnowledgeSource(
            workspace_id=workspace.id, kind="repo", name="api", uri="github.com/org/api"
        )
        session.add(source)
        session.flush()
        workspace_id, source_id = workspace.id, source.id
        session.commit()
    service = KnowledgeService.from_session_factory(factory, None, None)
    assert service.index(str(source_id), chunks).errors == []
    return service, KnowledgeScope(workspace_id=workspace_id)


def test_a_plain_english_question_finds_a_pascal_case_handler() -> None:
    service, scope = _bm25_service(
        [
            Chunk(content="public class ListActiveWidgetsQueryHandler { }", path="Handlers.cs"),
            Chunk(content="public class OrderTotals { }", path="Orders.cs"),
        ]
    )
    hits = service.search("active widgets", scope, k=5)
    assert [hit.path for hit in hits] == ["Handlers.cs"]
    # The exact identifier still finds it.
    assert service.search("ListActiveWidgetsQueryHandler", scope, k=5)[0].path == "Handlers.cs"


def test_the_keyword_leg_flags_the_file_an_identifier_names() -> None:
    service, scope = _bm25_service(
        [
            Chunk(content="class OrderTotals: pass", path="src/OrderTotals.py"),
            # Stored metadata cannot claim the flag.
            Chunk(
                content="OrderTotals().sum()",
                path="tests/test_orders.py",
                metadata={DEFINES_QUERY_IDENTIFIER: True},
            ),
        ]
    )
    flags = {
        r.chunk.path: r.chunk.metadata[DEFINES_QUERY_IDENTIFIER]
        for r in service.retriever.keyword("OrderTotals", scope, 5)
        if r.chunk is not None
    }
    assert flags == {"src/OrderTotals.py": True, "tests/test_orders.py": False}


def test_a_question_finds_a_file_by_its_path() -> None:
    service, scope = _bm25_service(
        [
            Chunk(content="export const x = 1;", path="src/billing/invoice_totals.ts"),
            Chunk(content="export const y = 2;", path="src/auth/session.ts"),
        ]
    )
    assert [hit.path for hit in service.search("invoice totals", scope, k=5)] == [
        "src/billing/invoice_totals.ts"
    ]


def test_one_file_never_fills_every_result_slot() -> None:
    big = [
        Chunk(content=f"widget widget handler part {n}", path="Big.cs", start_line=n * 10)
        for n in range(6)
    ]
    service, scope = _bm25_service(
        [*big, Chunk(content="widget handler", path="Small.cs", start_line=1)]
    )
    hits = service.search("widget handler", scope, k=5)
    # One result per file (#676); the file's other hits are listed as related.
    assert sorted(hit.path or "" for hit in hits) == ["Big.cs", "Small.cs"]
    [best] = [hit for hit in hits if hit.path == "Big.cs"]
    related = best.metadata["related"]
    assert 1 <= len(related) <= MAX_RELATED
    assert best.id not in {r["id"] for r in related}
    assert {r["start_line"] for r in related} <= {n * 10 for n in range(6)}


def test_a_summary_and_its_code_chunk_make_one_result() -> None:
    service, scope = _bm25_service(
        [
            Chunk(content="def retry_backoff(attempt): return 2 ** attempt", path="app/retry.py"),
            Chunk(
                content="app/retry.py: retry_backoff - def retry_backoff(attempt)",
                chunk_type=ChunkType.SUMMARY,
                path="app/retry.py",
            ),
        ]
    )
    hits = service.search("retry_backoff", scope, k=10)
    assert [hit.path for hit in hits] == ["app/retry.py"]
    assert len(hits[0].metadata["related"]) == 1


def test_test_files_rank_below_the_source_unless_the_query_asks_for_tests() -> None:
    service, scope = _bm25_service(
        [
            Chunk(content="def parse_retry_header(value): ...", path="app/retry.py"),
            Chunk(
                content="def test_parse_retry_header(): parse_retry_header parse_retry_header",
                path="tests/test_retry.py",
            ),
            Chunk(
                content="parse_retry_header mock parse_retry_header",
                path="src/__mocks__/retry.ts",
            ),
        ]
    )
    plain = service.search("parse retry header", scope, k=3)
    assert plain[0].path == "app/retry.py"
    [demoted] = [hit for hit in plain if hit.path == "tests/test_retry.py"]
    assert demoted.weight == pytest.approx(TEST_PATH_WEIGHT)
    asked = service.search("tests for parse retry header", scope, k=3)
    assert asked[0].path != "app/retry.py"
    assert all(hit.weight == pytest.approx(1.0) for hit in asked)


@pytest.mark.parametrize(
    "path",
    [
        "tests/test_retry.py",
        "pkg/retry_test.go",
        "src/retry.test.ts",
        "src/retry.spec.tsx",
        "src/App.Tests/RetryPolicyTests.cs",
        "src/Retry/RetryPolicyTest.java",
        "src/__mocks__/http.ts",
        "conftest.py",
        "web/e2e/login.ts",
        "src/MyApp.UnitTests/Helpers.cs",
    ],
)
def test_test_paths_are_recognised(path: str) -> None:
    assert is_test_path(path)


@pytest.mark.parametrize(
    "path", ["src/latest.py", "app/contest.py", "docs/testing-guide.md", "src/Attest.cs", None]
)
def test_source_paths_are_not_test_paths(path: str | None) -> None:
    assert not is_test_path(path)


@pytest.mark.parametrize(
    ("query", "asks"),
    [
        ("how are retries backed off", False),
        ("latest retry policy", False),
        ("tests for the retry policy", True),
        ("test_retry_policy", True),
        ("RetryPolicyTests", True),
        ("which mocks stub the http client", True),
    ],
)
def test_a_query_asks_about_tests(query: str, asks: bool) -> None:
    assert asks_about_tests(query) is asks
