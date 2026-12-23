"""Reading a document for what it states: its pages, one model call each.

No database here, so that a document can be read outside any transaction and what
it says stored afterwards (:meth:`scf_world.WorldModelService.store_reading`).
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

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
from scf_world.time import DocumentDate, Precision, bucket_start, ensure_utc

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
    document_date: DocumentDate | None = None


_MONTHS = tuple(name.lower() for name in calendar.month_name[1:])
_MONTH = "|".join(f"{name}|{name[:3]}" for name in _MONTHS) + "|sept"
_DATE_RE = re.compile(
    r"\b(?:(?P<iso>\d{4}-\d{2}-\d{2})(?:(?=T\d)|(?!\w))"
    rf"|(?:(?P<day>\d{{1,2}})(?:st|nd|rd|th)?\s+)?(?P<month>{_MONTH})\.?,?\s+(?P<year>\d{{4}})\b"
    rf"|(?P<month_us>{_MONTH})\.?\s+(?P<day_us>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<year_us>\d{{4}})\b)",
    re.IGNORECASE,
)
_FRONT_DATE_RE = re.compile(r"^(?:date|published|updated)\s*:\s*(\S.*)$", re.IGNORECASE)
_FRONT_MONTH_RE = re.compile(r"\d{4}-\d{2}")
#: What stands beside a date that is a line's own, not part of a sentence.
_BEFORE_DATE_RE = re.compile(
    r"(?:^|[:,;|(\[\u2013\u2014\u00b7-]|\b(?:date|dated|published|updated|written|created|posted)"
    r"(?:\s+on)?)[\s*_]*$",
    re.IGNORECASE,
)
_AFTER_DATE_RE = re.compile(r"^[\s*_]*(?:$|[,;|)\]\u2013\u2014\u00b7-]|T\d|by\b)", re.IGNORECASE)


def _as_date(match: re.Match[str]) -> DocumentDate | None:
    words = match[0]
    try:
        if match["iso"]:
            day = datetime.fromisoformat(match["iso"])
            return DocumentDate(day.replace(tzinfo=UTC), Precision.DAY, words)
        name = (match["month"] or match["month_us"])[:3].casefold()
        month = next(i for i, full in enumerate(_MONTHS, start=1) if full.startswith(name))
        number = match["day"] or match["day_us"]
        return DocumentDate(
            datetime(int(match["year"] or match["year_us"]), month, int(number or 1), tzinfo=UTC),
            Precision.DAY if number else Precision.MONTH,
            words,
        )
    except ValueError:  # no such day
        return None


def find_document_date(text: str) -> DocumentDate | None:
    """The date a document gives itself, with the words it was read from.

    From its front matter (``date``, ``published`` or ``updated``), its first heading and,
    where a date stands by itself, its first five lines. ``None`` when two of them disagree.
    """
    lines = text.lstrip("\ufeff").splitlines()
    found: list[DocumentDate | None] = []
    if lines and lines[0].strip() == "---":
        end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
        if end is not None:
            for line in lines[1:end]:
                if not (front := _FRONT_DATE_RE.match(line)):
                    continue
                value = front[1].strip("\"' ")
                if _FRONT_MONTH_RE.fullmatch(value):
                    value = f"{value}-01"
                    month = _as_date(m) if (m := _DATE_RE.match(value)) else None
                    if month is not None:
                        found.append(DocumentDate(month.instant, Precision.MONTH, front[1]))
                elif match := _DATE_RE.match(value):
                    found.append(_as_date(match))
            lines = lines[end + 1 :]
    lines = [line for line in lines if line.strip()]
    heading = next((line for line in lines if line.lstrip().startswith("#")), None)
    for line in dict.fromkeys([*([heading] if heading else []), *lines[:5]]):
        for match in _DATE_RE.finditer(line[:500]):
            if line == heading or (
                _BEFORE_DATE_RE.search(line[: match.start()])
                and _AFTER_DATE_RE.match(line[match.end() :])
            ):
                found.append(_as_date(match))
    dates = sorted(
        (date for date in found if date is not None),
        key=lambda date: date.precision is not Precision.DAY,
    )
    if not dates or any(
        bucket_start(dates[0].instant, date.precision) != date.instant for date in dates
    ):
        return None
    return dates[0]


def given_document_date(given: datetime) -> DocumentDate:
    """The date a caller gave a document, as a day."""
    return DocumentDate(bucket_start(ensure_utc(given), Precision.DAY), Precision.DAY)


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
    document_date: DocumentDate | None = None,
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
            page,
            doc_head,
            raw_items,
            known_names=list(known_names.values()),
            document_date=document_date,
        )
        drops.extend((index, drop) for drop in (*parse_drops, *verify_drops))
        for verified in accepted:
            if verified.subject_kind != "described":
                known_names.setdefault(verified.subject.casefold(), verified.subject)
            if verified.object_name is not None and verified.object_kind != "described":
                known_names.setdefault(verified.object_name.casefold(), verified.object_name)
            statements.append((index, verified))

    return Reading(len(pages), tuple(statements), tuple(drops), document_date)


__all__ = [
    "INGEST_BATCH_CHARS",
    "PageFailedError",
    "Reading",
    "find_document_date",
    "given_document_date",
    "read_pages",
    "split_pages",
]
