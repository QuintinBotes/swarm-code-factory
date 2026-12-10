"""Tests for ``scf_knowledge.text``: no token leaves in a uri; identifier queries and tokens."""

from __future__ import annotations

import unicodedata

import pytest

from scf_knowledge.text import (
    chunk_tokens,
    identifier_terms,
    query_terms,
    strip_uri_credentials,
    tokenize,
    tsvector_literal,
)


def test_identifier_terms_are_the_words_written_as_code() -> None:
    query = "where is PgVectorStore, getUser or iter_source_files? Load a Chunk of v2Client"
    assert identifier_terms(query) == {"pgvectorstore", "getuser", "iter_source_files", "v2client"}
    # A name that starts with an acronym is code too; a plural acronym is not.
    assert identifier_terms("MCPClient APIKey HTTPServer URLs PRs README") == {
        "mcpclient",
        "apikey",
        "httpserver",
    }
    assert identifier_terms("serialize and load the spec manifest") == frozenset()


@pytest.mark.parametrize(
    ("uri", "shown"),
    [
        ("oauth2:glpat-x@gitlab.test/o/r", "gitlab.test/o/r"),
        ("x-access-token:ghp_x@github.test/o/r", "github.test/o/r"),
        ("https://u:p@host/o/r", "https://host/o/r"),
        ("https://u:p@ss@host/o/r", "https://host/o/r"),  # an unescaped @ in the password
        ("https://user@host", "https://host"),
        ("git@github.test:o/r.git", "github.test:o/r.git"),
        ("https://github.test/o/r?access_token=t#frag", "https://github.test/o/r"),
        ("https://host/o/r?next=a@b", "https://host/o/r"),
        # Nothing to strip: an @ after the host is part of the path.
        ("github.test/org/api", "github.test/org/api"),
        ("https://registry.test/@scope/pkg", "https://registry.test/@scope/pkg"),
        ("docs/@team/handbook", "docs/@team/handbook"),
        ("mcp://notion", "mcp://notion"),
        ("", ""),
        # Shapes that leaked when the query was cut before the userinfo.
        (" https://u:SEKRET@host/o/a", "https://host/o/a"),
        ("//u:SEKRET@host/o/a", "//host/o/a"),
        ("https://u:SEK?RET@host/o/a", "https://host/o/a"),
        ("https://u:SEK#RET@host/o/a", "https://host/o/a"),
        ("ssh://git@github.test/o/a.git", "ssh://github.test/o/a.git"),
    ],
)
def test_strip_uri_credentials(uri: str, shown: str) -> None:
    assert strip_uri_credentials(uri) == shown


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


def test_words_keep_their_accented_letters() -> None:
    words = ["café", "über", "naïve", "größe", "日本語"]
    assert tokenize("Café ÜBER naïve Größe 日本語") == words
    # An accent may also be a character of its own after its letter.
    assert tokenize(unicodedata.normalize("NFD", "Café ÜBER naïve Größe 日本語")) == words
    assert query_terms("café") == ["café"]
    assert identifier_terms(unicodedata.normalize("NFD", "getCafé")) == {"getcafé"}


def test_a_stored_vector_stays_under_the_size_postgres_takes() -> None:
    tokens = [f"{'é' * 190}{n}" for n in range(6_000)]
    assert len(tsvector_literal(tokens).encode()) < 1_000_000


def test_chunk_tokens_include_the_file_name() -> None:
    assert chunk_tokens("x = 1", "src/widgets/ListActive.py") == [
        *tokenize("x = 1"),
        *["listactive", "list", "active", "py"],
    ]
    assert chunk_tokens("x", "src\\win\\Name.cs") == ["x", "name", "cs"]


def test_cap_query_terms_keeps_the_rarest_in_query_order() -> None:
    from scf_knowledge.text import MAX_QUERY_TERMS, cap_query_terms

    terms = [f"t{i}" for i in range(MAX_QUERY_TERMS + 4)]
    # Earlier terms are more common; t0 and t1 match nothing indexed.
    df = {term: 1000 - i for i, term in enumerate(terms) if i >= 2}
    kept = cap_query_terms(terms, df)
    assert kept == terms[4:]  # the 16 rarest counted terms, in query order
    assert len(kept) == MAX_QUERY_TERMS


def test_cap_query_terms_keeps_the_first_without_counts_and_short_queries_whole() -> None:
    from scf_knowledge.text import MAX_QUERY_TERMS, cap_query_terms

    terms = [f"t{i}" for i in range(40)]
    assert cap_query_terms(terms, None) == terms[:MAX_QUERY_TERMS]
    assert cap_query_terms(terms, {}) == terms[:MAX_QUERY_TERMS]
    assert cap_query_terms(terms[:3], {"t0": 5}) == terms[:3]
    assert len(query_terms(" ".join(terms))) == 40  # the choice is made from all of them
