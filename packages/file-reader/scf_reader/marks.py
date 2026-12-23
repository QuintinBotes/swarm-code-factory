"""What the parsers write: Markdown, with a line of its own where a page, a slide or the cells
of a sheet start.

A mark is an HTML comment: ``<!-- page 12 -->`` or ``<!-- sheet Budget B4:F19 -->``,
or of a recording ``<!-- time 0:01:05 0:01:32 Speaker 2 -->``. Nothing in
a file can write one, because :func:`plain` breaks what looks like the start of a comment.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

__all__ = ["UNSURE", "cell", "left_out", "markdown_table", "page_mark", "plain", "time_mark"]

#: Past this many columns, or this many cells for each one the file has, a table is written
#: as plain lines. ``scf_knowledge.html_text`` does the same for a page.
MAX_COLUMNS = 100
MAX_FILL = 4

# What XML and Postgres can't hold, and what would end a line that has to stay one.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x85\u2028\u2029\ud800-\udfff\ufffe\uffff]")


#: After a word or a stretch of speech that may be wrong. A quote with it makes no fact.
UNSURE = "[?]"


def page_mark(number: int) -> str:
    return f"<!-- page {number} -->"


def time_mark(start: float, end: float, speaker: int) -> str:
    """Where a recording's part is: whole seconds, never past its start."""
    first, last = int(start), max(int(start) + 1, round(end))
    return f"<!-- time {_clock(first)} {_clock(last)} Speaker {speaker} -->"


def _clock(seconds: int) -> str:
    return f"{seconds // 3_600}:{seconds // 60 % 60:02}:{seconds % 60:02}"


def left_out(hidden: int, what: str) -> list[str]:
    """The line that says what is hidden in a file, and so is not in its text."""
    return [f"_{hidden} hidden {what}{'s' if hidden > 1 else ''} left out._"] if hidden else []


def plain(text: str) -> str:
    """Text from a file, without what could be taken for a mark."""
    return _CONTROL.sub(" ", text).replace("<!--", "<! --")


def cell(text: str | None) -> str:
    """One cell of a table: one line, and no bar that isn't the table's own."""
    return " ".join(plain(text or "").split()).replace("|", "\\|")


def markdown_table(rows: Sequence[Sequence[str | None]]) -> str:
    """Rows of cells as a Markdown table, whose first row is the heading; lines if it is odd."""
    cells = [[cell(text) for text in row] for row in rows]
    cells = [row for row in cells if any(row)]
    if not cells:
        return ""
    width = max(map(len, cells))
    if width > MAX_COLUMNS or width * len(cells) > MAX_FILL * sum(map(len, cells)):
        # One wide row would pad every other one to its width: many times the file's text.
        return "\n".join(" | ".join(row) for row in cells)
    lines = ["| " + " | ".join([*row, *[""] * (width - len(row))]) + " |" for row in cells]
    lines.insert(1, "|" + " --- |" * width)
    return "\n".join(lines)
