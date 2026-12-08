"""Plain-English search over code identifiers (#525).

Natural-language questions must find PascalCase, camelCase and snake_case
symbols (split into words, plural-stemmed) and file paths, while an exact
identifier still matches itself, and one file must not fill every result slot.
Hermetic: in-memory SQLite, BM25 only.
"""

from __future__ import annotations

from sqlalchemy import create_engine

from scf_contracts.dtos import Chunk, KnowledgeScope
from scf_db.base import Base
from scf_db.models import KnowledgeSource, Workspace
from scf_db.session import create_session_factory
from scf_knowledge.service import MAX_RESULTS_PER_FILE, KnowledgeService
from scf_knowledge.text import chunk_tokens, query_terms, tokenize


def test_identifiers_yield_their_words_beside_the_whole_token() -> None:
    assert tokenize("class ListActiveWidgetsQueryHandler") == [
        "class",
        "listactivewidgetsqueryhandler",
        "list",
        "active",
        "widget",
        "query",
        "handler",
    ]
    assert tokenize("compute_rrf_score MCPClient getUser") == [
        "compute_rrf_score",
        "compute",
        "rrf",
        "score",
        "mcpclient",
        "mcp",
        "client",
        "getuser",
        "get",
        "user",
    ]


def test_plain_words_get_a_light_plural_stem() -> None:
    assert tokenize("widgets queries classes status this") == [
        "widgets",
        "widget",
        "queries",
        "query",
        "classes",
        "class",
        "status",
        "this",
    ]
    # Stopwords are never stemmed, so the query filter still drops them.
    assert query_terms("this is the widgets") == ["widgets", "widget"]


def test_chunk_tokens_include_the_file_name() -> None:
    assert chunk_tokens("x = 1", "src/widgets/ListActive.py") == [
        *tokenize("x = 1"),
        *["listactive", "list", "active", "py"],
    ]
    assert chunk_tokens("x", "src\\win\\Name.cs") == ["x", "name", "cs"]


def _service(chunks: list[Chunk]) -> tuple[KnowledgeService, KnowledgeScope]:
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
    service, scope = _service(
        [
            Chunk(content="public class ListActiveWidgetsQueryHandler { }", path="Handlers.cs"),
            Chunk(content="public class OrderTotals { }", path="Orders.cs"),
        ]
    )
    hits = service.search("active widgets", scope, k=5)
    assert [hit.path for hit in hits] == ["Handlers.cs"]
    # The exact identifier still finds it.
    assert service.search("ListActiveWidgetsQueryHandler", scope, k=5)[0].path == "Handlers.cs"


def test_a_question_finds_a_file_by_its_path() -> None:
    service, scope = _service(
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
    service, scope = _service(
        [*big, Chunk(content="widget handler", path="Small.cs", start_line=1)]
    )
    paths = [hit.path for hit in service.search("widget handler", scope, k=5)]
    assert paths.count("Big.cs") == MAX_RESULTS_PER_FILE
    assert "Small.cs" in paths
