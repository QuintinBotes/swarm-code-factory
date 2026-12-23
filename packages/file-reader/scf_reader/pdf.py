"""A PDF as Markdown: its text by position, column by column, and its ruled tables.

A PDF says where each word is, not what it belongs to. Words close together make a run; runs
on both sides of an empty strip make columns; and what crosses the strip, such as a title,
stands between them.
"""

from __future__ import annotations

import io
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import median
from typing import Any

import pdfplumber
from pdfminer.pdfdocument import PDFPasswordIncorrect
from pdfplumber.utils.exceptions import PdfminerException

from scf_reader.kinds import Refused
from scf_reader.marks import markdown_table, page_mark, plain
from scf_reader.scans import DPI, MAX_PIXELS, check, words_in

__all__ = ["MAX_PAGES", "read"]

MAX_PAGES = 500
#: A column has at least this many lines, each about this much of the page wide.
MIN_COLUMN_LINES = 4
MIN_COLUMN_WIDTH = 0.2
#: A gap this much of the letters' height is a space.
WORD_GAP = 0.15
#: The part of a page, at its top and its bottom, where a repeated line is a header or footer.
MARGIN = 0.1


@dataclass(frozen=True)
class Run:
    """Words on one line with no wide gap between them, a row of such, or a whole table."""

    x0: float
    x1: float
    top: float
    bottom: float
    text: str
    table: bool = False
    row: bool = False

    @property
    def height(self) -> float:
        return self.bottom - self.top


def read(data: bytes, scans: int | None = None) -> dict[str, Any]:
    drawn: dict[int, str] = {}
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            if len(pdf.pages) > MAX_PAGES:
                raise Refused(f"it has more than {MAX_PAGES} pages")
            pages = []
            for page in pdf.pages:
                pages.append((_runs(page), float(page.width), float(page.height)))
                if scans is not None and not pages[-1][0] and page.images:
                    drawn[page.page_number] = ""
                page.close()  # what it kept of the page
            if drawn:
                check(len(drawn), scans or 0)
                for number in drawn:
                    drawn[number] = _words_drawn(pdf.pages[number - 1])
                    pdf.pages[number - 1].close()
    except PdfminerException as exc:  # pdfplumber's wrapper around what pdfminer raised
        if isinstance(exc.args[0] if exc.args else None, PDFPasswordIncorrect):
            raise Refused("it is locked with a password") from None
        raise
    except PDFPasswordIncorrect:
        raise Refused("it is locked with a password") from None
    if not any(runs for runs, _, _ in pages) and not any(drawn.values()):
        if drawn:
            raise Refused("there is no text in it", scanned=len(drawn))
        raise Refused("This looks like a scan: there is no text in it")
    empty = [
        str(number)
        for number, (runs, _, _) in enumerate(pages, 1)
        if not (runs or drawn.get(number))
    ]
    repeated = _repeated(pages)
    parts = []
    for number, (runs, width, height) in enumerate(pages, 1):
        kept = [run for run in runs if _margin_key(run, height) not in repeated]
        text = drawn.get(number) or "\n\n".join(_blocks(kept, width))
        parts.append(f"{page_mark(number)}\n\n{text}".strip())  # an empty page shows as one
    if empty:
        more = ", and more" if len(empty) > 20 else ""
        parts.append(f"_No text on page {', '.join(empty[:20])}{more}._")
    return {"text": "\n\n".join(parts), "scanned": len(drawn)}


def _words_drawn(page: Any) -> str:
    """What is written in the picture that a page is."""
    dots = float(page.width) * float(page.height) / 72**2
    dpi = min(DPI, int((MAX_PIXELS / dots) ** 0.5))
    return words_in(page.to_image(resolution=dpi, antialias=True).original.convert("L"))


def _runs(page: Any) -> list[Run]:
    page = page.dedupe_chars()  # bold that is drawn as the same letter twice
    if 2 * sum(char["upright"] for char in page.chars) > len(page.chars):
        # Text on its side, such as that along an axis, is only in the way of the rest.
        page = page.filter(lambda item: item.get("upright", True))
    tables = [
        table
        for table in (page.find_tables() if page.rects or page.lines else [])
        if len(table.rows) > 1 and len(table.rows[0].cells) > 1
    ]
    found = []
    for table in tables:
        x0, top, x1, bottom = table.bbox
        if text := markdown_table(table.extract()):
            found.append(Run(x0, x1, top, bottom, text, table=True))
    words = [
        word
        for word in page.extract_words(x_tolerance_ratio=WORD_GAP)
        if not any(_inside(word, table.bbox) for table in tables)
    ]
    words.sort(key=lambda word: (word["top"], word["x0"]))
    line: list[Any] = []
    for word in words:
        # On the line when its middle is within the line's first word.
        if line and not line[0]["top"] <= (word["top"] + word["bottom"]) / 2 <= line[0]["bottom"]:
            found += _split(line)
            line = []
        line.append(word)
    return found + _split(line)


def _inside(word: Any, box: tuple[float, float, float, float]) -> bool:
    x, y = (word["x0"] + word["x1"]) / 2, (word["top"] + word["bottom"]) / 2
    return box[0] <= x <= box[2] and box[1] <= y <= box[3]


def _split(line: list[Any]) -> list[Run]:
    """A line's words as runs, cut where a gap is as wide as the letters are high."""
    runs: list[list[Any]] = []
    for word in sorted(line, key=lambda word: word["x0"]):
        if runs and word["x0"] - runs[-1][-1]["x1"] < word["bottom"] - word["top"]:
            runs[-1].append(word)
        else:
            runs.append([word])
    return [
        Run(
            x0=run[0]["x0"],
            x1=run[-1]["x1"],
            top=min(word["top"] for word in run),
            bottom=max(word["bottom"] for word in run),
            text=" ".join(plain(word["text"]) for word in run),
        )
        for run in runs
    ]


# --- headers and footers ---------------------------------------------------- #


def _margin_key(run: Run, page_height: float) -> tuple[bool, str] | None:
    """What a line in the margin is known by on every page; its numbers may differ."""
    at_top = run.bottom <= page_height * MARGIN
    if run.table or not (at_top or run.top >= page_height * (1 - MARGIN)):
        return None
    return at_top, re.sub(r"\d+", "#", run.text)


def _repeated(pages: Sequence[tuple[list[Run], float, float]]) -> set[tuple[bool, str] | None]:
    """The lines in the margin of three pages or more, and of more than half of them."""
    counts = Counter(
        key
        for runs, _, height in pages
        for key in {_margin_key(run, height) for run in runs}
        if key is not None
    )
    return {key for key, count in counts.items() if count >= 3 and count > len(pages) / 2}


# --- reading order ---------------------------------------------------------- #


def _blocks(runs: list[Run], page_width: float) -> list[str]:
    """The paragraphs and tables of ``runs`` in the order a person reads them."""
    strip = _strip(runs, page_width)
    if strip is None:
        return _paragraphs(runs)
    left: list[Run] = []
    right: list[Run] = []
    across: list[Run] = []
    for run in sorted(runs, key=lambda run: run.top):
        (left if run.x1 <= strip else right if run.x0 >= strip else across).append(run)
    blocks: list[str] = []
    for end in [*across, None]:
        for side in (left, right):
            above = [run for run in side if end is None or run.top < end.top]
            del side[: len(above)]
            blocks += _blocks(above, page_width)
        if end is not None:
            blocks += _paragraphs([end])
    return blocks


def _strip(runs: list[Run], page_width: float) -> float | None:
    """Where the empty strip between two columns is, if there are columns."""
    best: tuple[int, float] | None = None
    lines = [run for run in runs if not run.table]
    for x in sorted({run.x0 for run in lines}):
        left = [run for run in lines if run.x1 <= x]
        right = [run for run in lines if run.x0 >= x]
        if min(len(left), len(right)) < MIN_COLUMN_LINES:
            continue
        if any(
            median(run.x1 - run.x0 for run in side) < page_width * MIN_COLUMN_WIDTH
            for side in (left, right)
        ):
            continue  # a list of names and values, say: those are read across
        if min(max(r.bottom for r in left), max(r.bottom for r in right)) <= max(
            min(r.top for r in left), min(r.top for r in right)
        ):
            continue  # one is below the other
        crossing = len(runs) - len(left) - len(right)
        if best is None or crossing < best[0]:
            best = (crossing, x)
    return best[1] if best else None


def _paragraphs(runs: list[Run]) -> list[str]:
    """Runs of one column as paragraphs: a full line goes on in the next one."""
    rows: list[list[Run]] = []
    for run in sorted(runs, key=lambda run: (run.top, run.x0)):
        first = rows[-1][0] if rows else None
        if first and not (first.table or run.table) and run.top < first.top + first.height / 2:
            rows[-1].append(run)
        else:
            rows.append([run])
    lines = [_row(row) for row in rows]
    if not lines:
        return []
    blocks: list[str] = []
    right = max(run.x1 for run in lines)
    width = right - min(run.x0 for run in lines)
    for before, run in zip([None, *lines[:-1]], lines, strict=True):
        if (
            before is None
            or before.table
            or run.table
            or run.top - before.bottom > 0.8 * before.height
            or abs(run.height - before.height) > 0.2 * before.height
        ):
            blocks.append(run.text)
        elif before.row or run.row or before.x1 < right - 0.15 * width:  # it stopped early
            blocks[-1] += f"\n{run.text}"
        elif re.search(r"[^\W\d_]-$", blocks[-1]) and run.text[:1].islower():
            blocks[-1] = blocks[-1][:-1] + run.text
        else:
            blocks[-1] += f" {run.text}"
    return blocks


def _row(runs: list[Run]) -> Run:
    """Runs beside each other as one."""
    if len(runs) == 1:
        return runs[0]
    runs.sort(key=lambda run: run.x0)
    return Run(
        x0=runs[0].x0,
        x1=max(run.x1 for run in runs),
        top=min(run.top for run in runs),
        bottom=max(run.bottom for run in runs),
        text="  ".join(run.text for run in runs),
        row=True,
    )
