"""Search over SCF's own guides, as shipped with the running version (#753).

The guides are the user-facing Markdown pages of ``docs/``: the checkout's in
development, the ones ``deploy/docker/api.Dockerfile`` copies in the image. They
are read once and ranked in memory with the knowledge index's BM25, so a search
needs no network, no database and no configured model.
"""

from __future__ import annotations

from collections import Counter
from functools import lru_cache
from pathlib import Path

from scf_api import __version__
from scf_api.schemas.help import HelpGuide, HelpPassage, HelpSearchResponse
from scf_contracts import Chunk
from scf_knowledge.chunking import chunk_markdown
from scf_knowledge.stores import bm25_score
from scf_knowledge.text import chunk_tokens, query_terms

#: The pages written for the people who run and use SCF, under ``docs/``.
GUIDES = (
    "getting-started.md",
    "concepts.md",
    "architecture.md",
    "trust-layer.md",
    "integrations/*.md",
    "runbooks/*.md",
    "security/*.md",
    "self-hosting/*.md",
)


class GuideNotFoundError(LookupError):
    """No guide of that name ships with this version."""


@lru_cache(maxsize=1)
def _guides() -> dict[str, str]:
    """Every guide's text by its path under ``docs/``; empty when none ship."""
    for parent in Path(__file__).resolve().parents:
        docs = parent / "docs"
        if (docs / GUIDES[0]).is_file():
            return {
                path.relative_to(docs).as_posix(): path.read_text(encoding="utf-8")
                for pattern in GUIDES
                for path in sorted(docs.glob(pattern))
            }
    return {}


def _title(page: str, text: str) -> str:
    heading = next((line for line in text.splitlines() if line.startswith("# ")), None)
    return heading.removeprefix("# ").strip() if heading else page


@lru_cache(maxsize=1)
def _index() -> tuple[list[tuple[Chunk, list[str]]], Counter[str], float]:
    """Each passage with its tokens, how many passages hold a token, and the mean length."""
    passages = [
        (chunk, chunk_tokens(chunk.content, chunk.path))
        for page, text in _guides().items()
        for chunk in chunk_markdown(page, text)
    ]
    held = Counter(term for _, tokens in passages for term in set(tokens))
    return passages, held, sum(len(tokens) for _, tokens in passages) / max(len(passages), 1)


def search_help(query: str, limit: int) -> HelpSearchResponse:
    """The ``limit`` passages of the guides that match ``query`` best."""
    terms = query_terms(query)
    passages, held, mean = _index()
    scored = [
        (bm25_score(terms, tokens, held, len(passages), mean), index)
        for index, (_, tokens) in enumerate(passages)
    ]
    best = sorted((s for s in scored if s[0] > 0), key=lambda s: (-s[0], s[1]))[:limit]
    return HelpSearchResponse(
        version=__version__, results=[_passage(passages[index][0]) for _, index in best]
    )


def _passage(chunk: Chunk) -> HelpPassage:
    page = chunk.path or ""
    return HelpPassage(
        page=page,
        title=_title(page, _guides()[page]),
        heading=str(chunk.metadata.get("heading_path") or ""),
        line=chunk.start_line or 1,
        text=chunk.content.partition("\n")[2],  # without the breadcrumb line
    )


def read_guide(page: str) -> HelpGuide:
    """One whole guide by the ``page`` a search returned."""
    text = _guides().get(page)
    if text is None:
        raise GuideNotFoundError(f"no guide {page!r} ships with this version")
    return HelpGuide(version=__version__, page=page, title=_title(page, text), text=text)
