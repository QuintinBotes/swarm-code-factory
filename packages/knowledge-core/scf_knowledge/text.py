"""Shared tokenisation for the Knowledge/RAG retrieval layer.

A single tokeniser keeps the deterministic embedding client (semantic leg) and
the BM25 keyword store (lexical leg) consistent. Identifiers are preserved whole
(underscores and digits are word characters) so an exact symbol like
``compute_rrf_score`` survives as one token — the property the hybrid pipeline's
keyword leg depends on to recover matches the semantic leg dilutes.

Each identifier also yields its words (``ListActiveWidgetsQueryHandler`` adds
``list``, ``active``, ``widget``, ``query``, ``handler``), and plain words a
light plural stem, so a plain-English question finds code (#525). These are
added beside the whole token, never in place of it: an exact symbol still
matches itself, and chunks indexed before the split keep matching it.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping

#: Word = run of letters/digits/underscores (keeps identifiers intact).
_TOKEN_RE = re.compile(r"\w+")
#: Where an identifier splits into words: underscores, a lower-case letter or
#: digit before a capital (``getUser``), and an acronym's end (``MCPClient``).
_PART_SPLIT_RE = re.compile(r"_+|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _stem(word: str) -> str:
    """A light plural stem (the S-stemmer): ``widgets`` -> ``widget``.

    Only alphabetic words over three letters that are not stopwords, so short
    words, numbers and the stopword filter keep working on the original form.
    """
    if len(word) <= 3 or not word.isalpha() or word in ENGLISH_STOPWORDS:
        return word
    if word.endswith("ies") and not word.endswith(("eies", "aies")):
        return word[:-3] + "y"
    if word.endswith(("sses", "xes")):
        return word[:-2]
    if word.endswith("es") and not word.endswith(("aes", "ees", "oes")):
        return word[:-1]
    if word.endswith("s") and not word.endswith(("us", "ss")):
        return word[:-1]
    return word


def chunk_tokens(content: str, path: str | None) -> list[str]:
    """A stored chunk's tokens: its content's, then its file name's (#525).

    Every writer and the BM25 rescorer use this, so the stored ``tsv``, the
    statistics and the score all see the same tokens. Only the file name, not
    every directory: directory words (``apps``, ``packages``, ``tests``) land
    on every chunk under them and measurably cost ranking on the real-corpus
    eval, while the file name carries the words a question uses.
    """
    return tokenize(content) + tokenize((path or "").replace("\\", "/").rsplit("/", 1)[-1])


def tokenize(text: str, *, split_identifiers: bool = True) -> list[str]:
    """Lower-case word tokens: each whole, then its identifier words and stems.

    ``getUserNames`` yields ``getusernames``, ``get``, ``user``, ``name``;
    ``widgets`` yields ``widgets``, ``widget``. A token is never followed by a
    copy of itself. Without ``split_identifiers`` an identifier stays whole
    (queries: a symbol the caller wrote out is matched as that symbol).
    """
    tokens: list[str] = []
    # An accent written as its own character is no word character: compose it.
    for word in _TOKEN_RE.findall(unicodedata.normalize("NFC", text)):
        lowered = word.lower()
        tokens.append(lowered)
        parts = [part.lower() for part in _PART_SPLIT_RE.split(word) if len(part) > 1]
        if len(parts) > 1 and not split_identifiers:
            continue
        for part in parts if len(parts) > 1 else [lowered]:
            stemmed = _stem(part)
            if stemmed != lowered:
                tokens.append(stemmed)
    return tokens


#: English stopwords dropped from *queries* on every dialect (spec J §2.5
#: correction pass): the Postgres ``english`` tsearch stop list, restricted to
#: the plain ``[a-z]+`` forms the tokeniser can emit (the contraction forms
#: in that list — ``i'm``, ``don't`` — never survive tokenisation as one
#: token). Documents keep stopwords: they count toward ``token_count`` and
#: document-length normalisation, and stay in the stored ``tsv``. Sharing one
#: list means a stopword-only query returns no hits on SQLite and Postgres
#: alike instead of the old split (SQLite scored them, the ``english``
#: tsquery dropped them silently).
ENGLISH_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "about",
        "above",
        "after",
        "again",
        "against",
        "all",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "by",
        "can",
        "did",
        "do",
        "does",
        "doing",
        "don",
        "down",
        "during",
        "each",
        "few",
        "for",
        "from",
        "further",
        "had",
        "has",
        "have",
        "having",
        "he",
        "her",
        "here",
        "hers",
        "herself",
        "him",
        "himself",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "itself",
        "just",
        "me",
        "more",
        "most",
        "my",
        "myself",
        "no",
        "nor",
        "not",
        "now",
        "of",
        "off",
        "on",
        "once",
        "only",
        "or",
        "other",
        "our",
        "ours",
        "ourselves",
        "out",
        "over",
        "own",
        "s",
        "same",
        "she",
        "should",
        "so",
        "some",
        "such",
        "t",
        "than",
        "that",
        "the",
        "their",
        "theirs",
        "them",
        "themselves",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "under",
        "until",
        "up",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "you",
        "your",
        "yours",
        "yourself",
        "yourselves",
    }
)


#: Distinct query terms a search scores. Each one adds an IDF clause to the
#: Postgres candidate query, so its cost grows with the count (64 terms took
#: 17 s on ~640k chunks). Both dialects pick the same terms
#: (:func:`cap_query_terms`), so they still answer identically.
MAX_QUERY_TERMS = 16
#: Distinct terms :func:`query_terms` keeps (the first ones, in query order), for
#: :func:`cap_query_terms` to choose from. Postgres evaluates a tsquery
#: recursively and exceeds its stack at ~15k terms.
_MAX_TERM_CHOICES = 64


def query_terms(query: str) -> list[str]:
    """Distinct query tokens with stopwords dropped, order preserved.

    The single query-side token view shared by both BM25 dialects: a
    stopword-only query yields ``[]`` (and therefore no hits) everywhere.
    """
    # Identifiers stay whole here: documents carry both the whole symbol and its
    # words, so a written-out symbol keeps its precision and prose still finds
    # split identifiers (#525).
    tokens = tokenize(query, split_identifiers=False)
    terms = [term for term in dict.fromkeys(tokens) if term not in ENGLISH_STOPWORDS]
    return terms[:_MAX_TERM_CHOICES]


def cap_query_terms(terms: list[str], doc_freq: Mapping[str, int] | None) -> list[str]:
    """At most :data:`MAX_QUERY_TERMS` of ``terms``, kept in query order.

    With document frequencies the rarest terms stay: they carry the most IDF. A
    term with no count matches nothing indexed (or is too long to be counted),
    so it goes last. Without them the first terms stay.
    """
    if len(terms) <= MAX_QUERY_TERMS:
        return terms
    if not doc_freq:
        return terms[:MAX_QUERY_TERMS]

    def rarity(index: int) -> tuple[bool, int, int]:
        count = doc_freq.get(terms[index], 0)
        return (count <= 0, count, index)

    kept = set(sorted(range(len(terms)), key=rarity)[:MAX_QUERY_TERMS])
    return [term for index, term in enumerate(terms) if index in kept]


#: A word written as code: an underscore, a capital after a lower-case letter or
#: digit, or an acronym running into a word (``MCPClient``; ``URLs`` is not one).
_IDENTIFIER_SHAPE_RE = re.compile(r"_|[a-z0-9][A-Z]|[A-Z]{2}[a-z]{2}")


def identifier_terms(query: str) -> frozenset[str]:
    """Lower-cased query tokens written as code identifiers, as tokenised.

    ``PgVectorStore``, ``getUser``, ``MCPClient`` and ``iter_source_files`` qualify; a plain
    word (``chunk``, ``Load``) does not, so prose never reads as a symbol name
    just because some function shares the word.
    """
    words = _TOKEN_RE.findall(unicodedata.normalize("NFC", query))
    return frozenset(word.lower() for word in words if _IDENTIFIER_SHAPE_RE.search(word))


# -- Postgres lexemes ------------------------------------------------------ #
#
# Candidate generation on Postgres must see exactly the tokens the BM25
# rescorer sees. Every text-search parser rewrites tokens (``english`` stems
# and keeps ``self.retry`` whole; even ``simple`` splits ``retry_count`` at
# the underscore and drops ``__all__``'s edges), so SCF writes the tsvector
# and the tsquery itself, as quoted lexemes, and no parser runs.

#: Longest token used verbatim as a lexeme (Postgres refuses lexemes over
#: 2,046 bytes); longer tokens become a stable stand-in on both sides.
_LEXEME_MAX = 200
#: Postgres keeps positions 1..16,383 and at most 256 per lexeme.
_MAX_POSITION = 16_383
_MAX_POSITIONS_PER_LEXEME = 256
#: Stay under Postgres' 1 MB tsvector limit for pathological chunks.
_MAX_TSVECTOR_BYTES = 900_000


def pg_lexeme(token: str) -> str:
    """The lexeme a tokenizer token is stored and queried as."""
    if len(token) <= _LEXEME_MAX:
        return token
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]
    return f"{token[:64]}_{digest}"


def tsvector_literal(tokens: list[str]) -> str:
    """A ``tsvector`` input string holding ``tokens`` exactly, with positions."""
    positions: dict[str, list[int]] = {}
    for index, token in enumerate(tokens, start=1):
        kept = positions.setdefault(pg_lexeme(token), [])
        if len(kept) < _MAX_POSITIONS_PER_LEXEME:
            kept.append(min(index, _MAX_POSITION))
    parts: list[str] = []
    size = 0
    for lexeme, where in positions.items():
        part = f"'{lexeme}':{','.join(map(str, where))}"
        if size + len(part.encode()) > _MAX_TSVECTOR_BYTES:
            # Keep every remaining lexeme once rather than dropping words.
            part = f"'{lexeme}'"
            if size + len(part.encode()) > _MAX_TSVECTOR_BYTES:
                break
        parts.append(part)
        size += len(part.encode()) + 1
    return " ".join(parts)


def tsquery_literal(terms: list[str]) -> str:
    """An OR ``tsquery`` input string matching any of ``terms`` exactly."""
    return " | ".join(f"'{lexeme}'" for lexeme in dict.fromkeys(pg_lexeme(t) for t in terms))


# -- Repository instruction files ------------------------------------------ #


def storable(text: str) -> str:
    """``text`` as PostgreSQL and UTF-8 can hold it: no NUL, no half of a surrogate pair."""
    return text.replace("\0", "").encode("utf-8", "replace").decode("utf-8")


def is_instruction_path(path: str | None) -> bool:
    """True for repo instruction files: AGENTS.md, CLAUDE.md, .cursor/rules/*."""
    if not path or path.startswith(("http://", "https://")):  # a web page is not the repository's
        return False
    normalised = path.replace("\\", "/")
    basename = normalised.rsplit("/", 1)[-1]
    if basename in {"AGENTS.md", "CLAUDE.md"}:
        return True
    return "/.cursor/rules/" in f"/{normalised}"


# -- Source uris shown to callers ------------------------------------------ #

#: An optional ``scheme://`` then everything up to the last ``@`` before the
#: first ``/``: the userinfo, also in scheme-less git remotes such as
#: ``oauth2:glpat-x@gitlab.test/o/r`` (where ``urlsplit`` sees no host at all).
# Up to the last ``@`` before the first ``/`` (after ``scheme://`` or ``//``), so a ``?``,
# ``#`` or ``@`` inside a password goes with it.
_USERINFO_RE = re.compile(r"^((?:[A-Za-z][A-Za-z0-9+.-]*:)?//)?[^/]*@")


def strip_uri_credentials(uri: str) -> str:
    """``uri`` as it may leave the server: no ``user:token@`` before the host,
    and no query string or fragment (both can carry tokens too)."""
    without_userinfo = _USERINFO_RE.sub(r"\1", uri.strip(), count=1)
    return re.split(r"[?#]", without_userinfo, maxsplit=1)[0]


__all__ = [
    "ENGLISH_STOPWORDS",
    "MAX_QUERY_TERMS",
    "cap_query_terms",
    "chunk_tokens",
    "identifier_terms",
    "is_instruction_path",
    "pg_lexeme",
    "query_terms",
    "storable",
    "strip_uri_credentials",
    "tokenize",
    "tsquery_literal",
    "tsvector_literal",
]
