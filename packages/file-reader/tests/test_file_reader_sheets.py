"""An Excel file as Markdown. Every file here is made by the test."""

from __future__ import annotations

import datetime
import io
import re
import zipfile

import pytest
from openpyxl import Workbook

from scf_reader.kinds import Refused
from scf_reader.server import read_apart
from scf_reader.sheets import read


def saved(book: Workbook) -> bytes:
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def changed(data: bytes, name: str, old: str, new: str) -> bytes:
    """The file with ``old`` replaced in the part ``name``."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as given, zipfile.ZipFile(out, "w") as made:
        for entry in given.namelist():
            body = given.read(entry)
            if entry == name:
                assert old in body.decode()
                body = body.decode().replace(old, new).encode()
            made.writestr(entry, body)
    return out.getvalue()


def test_each_table_of_a_sheet_says_which_cells_it_is() -> None:
    book = Workbook()
    sheet = book.active
    sheet.title = "Budget 2026"
    sheet["B2"] = "Costs of the fleet"
    for row in (["Part", "Price", "Share"], ["Hull", 1200.0, 0.25], ["Sail", 0.1 + 0.2, 1]):
        sheet.append([None, *row])
    sheet["D4"].number_format = "0%"
    sheet["F8"] = datetime.datetime(2026, 5, 1)
    sheet["G8"] = datetime.datetime(2026, 5, 1, 9, 30)
    sheet["F9"] = True
    assert read(saved(book))["text"] == (
        "<!-- sheet Budget 2026 B2:D5 -->\n\n## Budget 2026\n\nCosts of the fleet\n\n"
        "| Part | Price | Share |\n| --- | --- | --- |\n"
        "| Hull | 1200 | 25% |\n| Sail | 0.3 | 1 |\n\n"
        "<!-- sheet Budget 2026 F8:G9 -->\n\n"
        "| 2026-05-01 | 2026-05-01 09:30:00 |\n| --- | --- |\n| TRUE |  |"
    )


def test_a_formula_is_the_value_that_was_saved() -> None:
    book = Workbook()
    book.active.append(["Total", "=1+1"])
    data = saved(book)
    assert "=1+1" not in read(data)["text"]
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        body = archive.read("xl/worksheets/sheet1.xml").decode()
    found = re.search(r"<f>1\+1</f>(<v ?/>|<v></v>)", body)
    assert found
    data = changed(data, "xl/worksheets/sheet1.xml", found[0], "<f>1+1</f><v>2</v>")
    assert "| Total | 2 |" in read(data)["text"]


def test_a_hidden_sheet_is_left_out_and_a_name_cannot_write_a_mark() -> None:
    book = Workbook()
    book.active.append(["shown"])
    for name in ("Salaries", "Old"):
        book.create_sheet(name).append(["secret"])
    book["Salaries"].sheet_state = "hidden"
    book["Old"].sheet_state = "veryHidden"
    name = 'name="a&#10;&lt;!-- page 9 --&gt;"'
    data = changed(saved(book), "xl/workbook.xml", 'name="Sheet"', name)
    text = read(data)["text"]
    assert "secret" not in text and text.endswith("_2 hidden sheets left out._")
    assert text.startswith("<!-- sheet a <! -- page 9 --> A1:A1 -->\n\n")


def test_a_cell_far_away_costs_nothing_and_limits_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    book = Workbook()
    book.active["A1"] = "here"
    book.active["XFD1048576"] = "there"
    text = read(saved(book))["text"]
    assert "A1:A1" in text and "XFD1048576:XFD1048576" in text
    monkeypatch.setattr("scf_reader.sheets.MAX_CELLS", 1)
    with pytest.raises(Refused, match="more than 1 cells"):
        read(saved(book))
    monkeypatch.setattr("scf_reader.sheets.MAX_SHEETS", 0)
    with pytest.raises(Refused, match="more than 0 sheets"):
        read(saved(book))
    with pytest.raises(Refused, match="no text"):
        monkeypatch.undo()
        read(saved(Workbook()))


def test_it_is_read_in_the_process_that_may_start_nothing() -> None:
    # On Linux that limit is real, and what openpyxl loads must keep to it.
    book = Workbook()
    book.active.append(["Part", "Price"])
    assert "Part" in read_apart("a.xlsx", saved(book))["text"]
