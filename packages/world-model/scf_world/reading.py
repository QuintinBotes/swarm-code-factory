"""Reading a document for what it states: its pages, one model call each.

No database here, so that a document can be read outside any transaction and what
it says stored afterwards (:meth:`scf_world.WorldModelService.store_reading`).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from scf_contracts import PROVIDER_FAILURE_STOP_REASONS, ModelRequest, ModelResponse
from scf_knowledge.chunking import chunk_paragraphs
from scf_world.extraction import (
    DropReason,
    ExtractionDrop,
    VerifiedStatement,
    build_request,
    parse_reply,
    verify,
)
from scf_world.ledger import WorldModelError

#: A page: paragraphs are sent to the model in batches of up to this many characters,
#: one call per batch rather than one per paragraph (#526).
INGEST_BATCH_CHARS = 6_000


class PageFailedError(WorldModelError):
    """The model gave no usable answer for a page."""


@dataclass(frozen=True)
class Reading:
    """What a document's pages state, each item with the index of its page."""

    pages: int
    statements: tuple[tuple[int, VerifiedStatement], ...]
    drops: tuple[tuple[int, ExtractionDrop], ...]


def split_pages(
    source_ref: str, text: str, max_chars: int = INGEST_BATCH_CHARS, *, read_before: str = ""
) -> list[str]:
    """Join consecutive paragraphs into pages of at most ``max_chars``.

    Paragraphs of ``read_before``, the version that was read last, are left out. A
    paragraph longer than ``max_chars`` is a page on its own. Each page is what the model
    sees and what quotes and offsets are verified against.
    """
    known = {" ".join(c.content.split()) for c in chunk_paragraphs(source_ref, read_before)}
    pages: list[list[str]] = []
    size = 0
    for paragraph in (chunk.content for chunk in chunk_paragraphs(source_ref, text)):
        if " ".join(paragraph.split()) in known:
            continue
        if pages and size + len(paragraph) + 2 <= max_chars:
            pages[-1].append(paragraph)
            size += len(paragraph) + 2
        else:
            pages.append([paragraph])
            size = len(paragraph)
    return ["\n\n".join(page) for page in pages]


def read_pages(
    pages: Sequence[str],
    *,
    title: str,
    doc_head: str,
    complete: Callable[[ModelRequest], ModelResponse],
    model: str = "",
    strict: bool = False,
) -> Reading:
    """Read ``pages`` in order, each knowing the names the ones before it used.

    A page the model cannot answer is a ``chunk_unextracted`` drop, or with
    ``strict`` a :class:`PageFailedError` (or the call's own error).
    """
    known_names: dict[str, str] = {}
    statements: list[tuple[int, VerifiedStatement]] = []
    drops: list[tuple[int, ExtractionDrop]] = []

    for index, page in enumerate(pages):
        request = build_request(
            title=title,
            doc_head=doc_head,
            known_names=list(known_names.values()),
            chunk_text=page,
            model=model,
        )
        try:
            response = complete(request)
        except Exception as exc:  # one page fails, the rest continue
            if strict:
                raise
            failure = {"error": f"{type(exc).__name__}: {exc}"[:512]}
            drops.append((index, ExtractionDrop(DropReason.CHUNK_UNEXTRACTED, failure)))
            continue
        if response.stop_reason in PROVIDER_FAILURE_STOP_REASONS and not response.content.strip():
            if strict:
                raise PageFailedError(f"page {index + 1}: model stopped, {response.stop_reason}")
            failure = {"stop_reason": response.stop_reason}
            drops.append((index, ExtractionDrop(DropReason.CHUNK_UNEXTRACTED, failure)))
            continue

        raw_items, parse_drops = parse_reply(response.content)
        if strict and not raw_items and any(set(d.item or {}) == {"text"} for d in parse_drops):
            raise PageFailedError(f"page {index + 1}: the model's reply could not be read")
        accepted, verify_drops = verify(
            page, doc_head, raw_items, known_names=list(known_names.values())
        )
        drops.extend((index, drop) for drop in (*parse_drops, *verify_drops))
        for verified in accepted:
            if verified.subject_kind != "described":
                known_names.setdefault(verified.subject.casefold(), verified.subject)
            if verified.object_name is not None and verified.object_kind != "described":
                known_names.setdefault(verified.object_name.casefold(), verified.object_name)
            statements.append((index, verified))

    return Reading(len(pages), tuple(statements), tuple(drops))


__all__ = ["INGEST_BATCH_CHARS", "PageFailedError", "Reading", "read_pages", "split_pages"]
