"""Keeping words that were removed for good from coming back (#759).

A removal leaves no words behind, only keyed hashes of them: of each quote, with its
length in words, and of the statement itself. New text is compared with the first by
sliding a window of each length over it, and a match is masked.
"""

from __future__ import annotations

import bisect
import hashlib
import hmac
import re
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_contracts.dtos import Chunk
from scf_db.models.world import REMOVED_TEXT, WorldRemoval
from scf_knowledge.chunking import CELL_END_RE, TABLE_RULE_RE

__all__ = [
    "REMOVED_TEXT",
    "RemovalKey",
    "Removals",
    "least_words",
    "mask_passages",
    "redacted_chunks",
    "strings",
    "title_of",
    "widened",
    "words",
]

#: Supplies the key of the hashes, a subkey of the instance secret.
RemovalKey = Callable[[], bytes]

_WORD = re.compile(r"\w+")


def words(text: str) -> str:
    """``text``'s words, lower case, with single spaces."""
    return " ".join(word for word, _, _ in _words(text))


def strings(item: object) -> list[str]:
    """Every text in ``item``, which may be nested."""
    if isinstance(item, str):
        return [item]
    if isinstance(item, Mapping):
        return [text for value in item.values() for text in strings(value)]
    if isinstance(item, (list, tuple)):
        return [text for value in item for text in strings(value)]
    return []


def _words(text: str) -> list[tuple[str, int, int]]:
    return [(m.group().casefold(), *m.span()) for m in _WORD.finditer(text)]


class Removals:
    """The hashes of what one workspace removed."""

    def __init__(self, key: bytes, stored: Iterable[dict[str, Any]] = ()) -> None:
        self._key = key
        self._quotes: dict[int, set[str]] = {}
        self._statements: set[str] = set()
        for fingerprints in stored:
            self._statements.update(fingerprints.get("statement", ()))
            for length, digest in fingerprints.get("quotes", ()):
                self._quotes.setdefault(length, set()).add(digest)

    @classmethod
    def of(cls, session: Session, workspace_id: uuid.UUID, key: RemovalKey | None) -> Removals:
        """What ``workspace_id`` removed. Without a ``key`` to check it with, it raises."""
        stored = [
            fingerprints
            for fingerprints in session.scalars(
                select(WorldRemoval.fingerprints).where(WorldRemoval.workspace_id == workspace_id)
            )
            if fingerprints
        ]
        if not stored:
            return cls(b"")
        if key is None:
            raise RuntimeError("this workspace removed facts: writing to it needs the removal key")
        return cls(key(), stored)

    # --- quotes -------------------------------------------------------- #

    def quote(self, text: str) -> list[list[Any]]:
        """The hash to store of one quote; ``[]`` when it has no words."""
        words = [word for word, _, _ in _words(text)]
        return [[len(words), self._hash("quote", words)]] if words else []

    def mask(self, text: str) -> str:
        """``text`` with every removed quote replaced."""
        return self.mask_pieces([text], [0])[0]

    def found_in(self, item: object) -> bool:
        """Whether any text in ``item`` holds a removed quote."""
        return any(
            True
            for text in strings(item)
            for _ in self._found([word for word, _, _ in _words(text)])
        )

    def mask_pieces(self, texts: Sequence[str], starts: Sequence[int]) -> list[str]:
        """:meth:`mask` for a text cut in pieces: a quote that runs on from one to the next is
        found too. Each piece's words count from its ``start``."""
        parts = [(start, len(text)) for text, start in zip(texts, starts, strict=True)]
        spans = self.spans(texts, parts, [" "] * len(texts))
        return [_cut(text, of_text) for text, of_text in zip(texts, spans, strict=True)]

    def spans(
        self, texts: Sequence[str], parts: Sequence[tuple[int, int]], after: Sequence[str]
    ) -> list[list[tuple[int, int]]]:
        """Where in each of ``texts`` a removed quote stands, when only the ``parts`` of them
        count and ``after`` each comes what is given there."""
        out: list[list[tuple[int, int]]] = [[] for _ in texts]
        if not self._quotes:
            return out
        joined, offsets = "", []
        for text, (begin, end), between in zip(texts, parts, after, strict=True):
            offsets.append(len(joined))
            joined += text[begin:end] + between
        words = _words(joined)
        for first, last in self._found([word for word, _, _ in words]):
            begin, end = words[first][1], words[last - 1][2]
            at = bisect.bisect_right(offsets, begin) - 1
            while at < len(offsets) and offsets[at] < end:
                shift = parts[at][0] - offsets[at]
                here = max(begin + shift, parts[at][0]), min(end + shift, parts[at][1])
                if found := [m.span() for m in _WORD.finditer(texts[at], *here)]:
                    out[at].append((found[0][0], found[-1][1]))
                at += 1
        return out

    def _found(self, words: Sequence[str]) -> Iterator[tuple[int, int]]:
        # shortcut: one hash per word and length; index the lengths once a workspace has hundreds.
        for length, digests in self._quotes.items():
            for first in range(len(words) - length + 1):
                if self._hash("quote", words[first : first + length]) in digests:
                    yield first, first + length

    # --- statements ---------------------------------------------------- #

    def statement(
        self, subjects: Iterable[str], relations: Iterable[str], targets: Iterable[str]
    ) -> list[str]:
        """The hashes of a statement, for every way its three parts are written."""
        of_target = list(targets)
        of_relation = list(relations)
        return [
            self._hash("statement", [" ".join(part.casefold().split()) for part in parts])
            for parts in (
                (subject, relation, target)
                for subject in subjects
                for relation in of_relation
                for target in of_target
            )
        ]

    def stated_in(self, item: Mapping[str, Any]) -> bool:
        """Whether ``item``, a statement as a model or a suggestion gives it, was removed."""

        def given(*keys: str) -> list[str]:
            return [str(item[key]) for key in keys if item.get(key)]

        return self.refuses(
            self.statement(
                given("subject", "subject_id", "subject_name"),
                given("phrase", "predicate_key"),
                given("object", "object_id", "object_name", "value"),
            )
        )

    def refuses(self, hashes: Iterable[str]) -> bool:
        return not self._statements.isdisjoint(hashes)

    @property
    def longest(self) -> int:
        """How many words the longest removed quote has."""
        return max(self._quotes, default=0)

    @property
    def any_statements(self) -> bool:
        return bool(self._statements)

    def _hash(self, kind: str, parts: Sequence[str]) -> str:
        message = "\0".join((kind, *parts)).encode()
        return hmac.digest(self._key, message, "sha256").hex()


def title_of(passage: Any) -> str:
    """What a stored passage's document is called, or nothing."""
    return (passage.chunk_metadata or {}).get("title") or ""


def mask_passages(removals: Removals, path: str | None, passages: Sequence[Any]) -> list[str]:
    """The texts of one document's passages, in their order, with every removed quote replaced:
    also one that runs from one passage into the next."""
    texts = [passage.content for passage in passages]
    if path is None:
        return [removals.mask(text) for text in texts]
    apart = [" "] * len(texts)
    whole, starts, header = [(0, len(text)) for text in texts], [], None
    for passage, text in zip(passages, texts, strict=True):
        first = text.partition("\n")[0]
        # It begins with the document's path, or the title of one that was added by hand.
        repeated = first == header or first.startswith((path, title_of(passage) or path))
        starts.append((len(first) if repeated else 0, len(text)))
        header = first
    # Each by itself; past the line that each piece repeats, so that a quote runs on; and past
    # the rest that the pieces of a table repeat (#784).
    ways = [([text], [part], [""]) for text, part in zip(texts, whole, strict=True)]
    found = [removals.spans(*way)[0] for way in ways]
    ways = [(texts, starts, apart)]
    rows = [
        (_rows_from(text, start), end) for text, (start, end) in zip(texts, starts, strict=True)
    ]
    if rows != starts:
        rows, together = _cut_cells(texts, rows)
        # A long cell is cut between words, or inside one where there is no space.
        ways += [(texts, rows, apart), (texts, rows, together)]
    for way in ways:
        for of_text, more in zip(found, removals.spans(*way), strict=True):
            of_text += more
    return [_cut(text, of_text) for text, of_text in zip(texts, found, strict=True)]


def _rows_from(text: str, start: int) -> int:
    """Where a piece of a table goes on after its heading row; ``start`` if it is no such piece."""
    lines = text[start:].lstrip("\n").split("\n", 2)
    if len(lines) < 3 or "|" not in lines[0] or not TABLE_RULE_RE.match(lines[1]):
        return start
    return len(text) - len(lines[2])


def _cut_cells(
    texts: Sequence[str], rows: Sequence[tuple[int, int]]
) -> tuple[list[tuple[int, int]], list[str]]:
    """``rows`` with only the cell that was cut, of each two pieces of one row, and what comes
    after each piece."""
    out, after = list(rows), [" "] * len(rows)
    for at in range(len(rows) - 1):
        one, two = (_cells(texts[i], *rows[i]) for i in (at, at + 1))
        differ = [
            i
            for i, (a, b) in enumerate(zip(one, two, strict=False))
            if texts[at][slice(*a)] != texts[at + 1][slice(*b)]
        ]
        if len(one) == len(two) and len(differ) == 1:
            out[at] = out[at][0], one[differ[0]][1]
            out[at + 1] = two[differ[0]][0], out[at + 1][1]
            after[at] = ""
    return out, after


def _cells(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Where the cells of a table's row are; none when there is more than one row."""
    row = text[start:end]
    if "|" not in row or "\n" in row.strip("\n"):
        return []
    out, at = [], 0
    for cell in CELL_END_RE.split(row):
        begin = start + at + len(cell) - len(cell.lstrip())
        out.append((begin, begin + len(cell.strip())))
        at += len(cell) + 1
    return out


def least_words(path: str | None, text: str) -> int:
    """How many words a passage has at least that no other one repeats."""
    first, cut, _ = text.partition("\n")
    start = _rows_from(text, len(first) if cut or first.startswith(path or "\n") else 0)
    cells = _cells(text, start, len(text)) or [(start, len(text))]
    return max(len(_WORD.findall(text, *cell)) for cell in cells)


def _cut(text: str, spans: list[tuple[int, int]]) -> str:
    """``text`` with every span replaced, overlapping ones once."""
    out: list[str] = []
    at = 0
    merged: list[tuple[int, int]] = []
    for begin, end in sorted(spans):
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((begin, end))
    for begin, end in merged:
        out += [text[at:begin], REMOVED_TEXT]
        at = end
    return "".join(out) + text[at:]


def widened(quote: str, text: str, *, least: int = 5) -> set[str]:
    """``quote`` wherever it stands in ``text``, in whole words and at least ``least`` of them.

    A shorter one takes in its neighbours, so that a common word is not masked everywhere.
    """
    spans = [span for _, *span in _words(text)]
    found: set[str] = set()
    pattern = r"\s+".join(map(re.escape, quote.split()))
    for match in re.finditer(pattern, text) if pattern else ():
        inside = [i for i, (b, e) in enumerate(spans) if e > match.start() and b < match.end()]
        if not inside:
            continue
        first, last = inside[0], inside[-1]
        while last - first + 1 < min(least, len(spans)):
            if last < len(spans) - 1:
                last += 1
            if first > 0 and last - first + 1 < least:
                first -= 1
        found.add(text[spans[first][0] : spans[last][1]])
    return found


def redacted_chunks(chunks: Sequence[Chunk], redact: Callable[[str], str]) -> list[Chunk]:
    """``chunks`` with ``redact`` applied, re-hashing any it changed."""
    out: list[Chunk] = []
    for chunk in chunks:
        content = redact(chunk.content)
        if content != chunk.content:
            content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            chunk = chunk.model_copy(update={"content": content, "content_hash": content_hash})
        out.append(chunk)
    return out
