"""An Excel file as Markdown: the filled cells of each sheet, as tables.

A cell is the value that was last saved, never its formula.
"""

from __future__ import annotations

import datetime
from collections.abc import Iterator
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from scf_reader.kinds import Refused
from scf_reader.marks import left_out, markdown_table, plain
from scf_reader.office import checked

__all__ = ["MAX_CELLS", "MAX_SHEETS", "read"]

MAX_SHEETS = 500
MAX_CELLS = 200_000

#: A row's number, and the text of its cells by column.
_Row = tuple[int, dict[int, str]]


def read(data: bytes) -> dict[str, Any]:
    book = load_workbook(
        checked(data, "xl/workbook.xml"), read_only=True, data_only=True, keep_links=False
    )
    if len(book.worksheets) > MAX_SHEETS:
        raise Refused(f"it has more than {MAX_SHEETS} sheets")
    parts: list[str] = []
    cells = hidden = 0
    for sheet in book.worksheets:
        if sheet.sheet_state != "visible":
            hidden += 1
            continue
        name = " ".join(plain(sheet.title).split())
        heading = [f"## {name}"]
        block: list[_Row] = []
        for row in _rows(sheet):
            cells += len(row[1])
            if cells > MAX_CELLS:
                raise Refused(f"it has more than {MAX_CELLS:,} cells")
            if block and row[0] > block[-1][0] + 1:  # an empty row between them
                parts += _block(name, heading, block)
                block, heading = [], []
            block.append(row)
        if block:
            parts += _block(name, heading, block)
    if not parts:
        raise Refused("there is no text in it")
    return {"text": "\n\n".join([*parts, *left_out(hidden, "sheet")]), "notes": []}


def _rows(sheet: Any) -> Iterator[_Row]:
    """The rows that hold something."""
    sheet.reset_dimensions()  # what a file says its size is may be anything
    for number, row in enumerate(sheet.iter_rows(), start=1):
        found = {cell.column: _shown(cell) for cell in row if cell.value is not None}
        found = {column: text for column, text in found.items() if text}
        if found:
            yield number, found


def _block(name: str, heading: list[str], rows: list[_Row]) -> list[str]:
    """Rows that follow each other: a table, below the lines of text over it."""
    first, last = (pick(min_max for _, row in rows for min_max in row) for pick in (min, max))
    where = f"{get_column_letter(first)}{rows[0][0]}:{get_column_letter(last)}{rows[-1][0]}"
    blocks = [f"<!-- sheet {name} {where} -->", *heading]
    if last > first:
        while len(rows) > 1 and len(rows[0][1]) == 1:  # a title, not the heading of a table
            blocks.append(" ".join(next(iter(rows[0][1].values())).split()))
            rows = rows[1:]
    # each row only to its last cell: the table pads them, or doesn't when that is too much
    cells = [[row.get(column) for column in range(first, max(row) + 1)] for _, row in rows]
    blocks.append(markdown_table(cells))
    return blocks


def _shown(cell: Any) -> str:
    """A value as a person sees it, as far as that matters for finding or quoting it."""
    value = cell.value
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime.datetime):
        midnight = value.time() == datetime.time()
        return value.date().isoformat() if midnight else value.isoformat(" ", "seconds")
    if isinstance(value, int | float):
        if "%" in (cell.number_format or ""):
            return f"{value * 100:.12g}%"
        return f"{value:.15g}" if isinstance(value, float) else str(value)
    return plain(str(value)).strip()
