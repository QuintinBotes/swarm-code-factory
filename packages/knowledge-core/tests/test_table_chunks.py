"""Tables cut between their rows, and the place in a file that a chunk is from (#784)."""

from __future__ import annotations

import re
import time

import pytest

from scf_knowledge.chunking import (
    TABLE_RULE_RE,
    chunk_markdown,
    chunk_paragraphs,
    csv_to_markdown,
)

HEAD = "| Plan | Price |\n| --- | --- |"


def rows(count: int) -> list[str]:
    return [f"| plan {n} | {n * 10} euro |" for n in range(count)]


def test_a_long_table_is_cut_between_rows_and_each_part_has_the_heading_row() -> None:
    table = rows(40)
    src = "\n".join(["## Prices", "", "All of them.", "", HEAD, *table, "", "After."])
    chunks = chunk_markdown("a.md", src, max_chars=300)
    seen: list[str] = []
    for chunk in chunks:
        assert len(chunk.content) <= 300
        lines = [line for line in chunk.content.splitlines() if line.startswith("|")]
        if lines:
            assert "\n".join(lines[:2]) == HEAD
            seen += lines[2:]
    assert seen == table
    # The lines named are those of the rows, not of the heading that is repeated.
    third = next(chunk for chunk in chunks if "| plan 30 |" in chunk.content)
    source = src.splitlines()
    assert third.start_line is not None
    assert third.end_line is not None
    named = source[third.start_line - 1 : third.end_line]
    assert third.content.splitlines()[3 : 3 + len(table)][: len(named)] == [
        line for line in named if line.startswith("|")
    ]


def test_what_a_reader_gets_has_the_heading_row_too() -> None:
    parts = [
        c.content for c in chunk_paragraphs("a.md", "\n".join([HEAD, *rows(40)]), max_chars=300)
    ]
    assert len(parts) > 3
    assert all(part.startswith(HEAD + "\n| plan ") for part in parts)


def test_a_row_that_is_too_long_is_cut_inside_its_longest_cell() -> None:
    long = " ".join(f"word{n}" for n in range(100))
    chunks = chunk_paragraphs("a.md", f"{HEAD}\n| big | {long} |\n| small | 1 |", max_chars=200)
    cut, last = chunks[:-1], chunks[-1]
    assert len(cut) > 3
    for chunk in cut:
        assert len(chunk.content) <= 200
        assert chunk.content.startswith(f"{HEAD}\n| big | word")
        assert chunk.content.endswith(" |")
        assert (chunk.start_line, chunk.end_line) == (3, 3)
    said = " ".join(c.content.splitlines()[2].split("|")[2].strip() for c in cut)
    assert said == long
    assert last.content == f"{HEAD}\n| small | 1 |"


@pytest.mark.parametrize("wide", [200, 2000])
def test_a_heading_row_that_takes_the_room_is_shortened(wide: int) -> None:
    src = "\n".join([f"| {'h' * wide} | Price |", "| --- | --- |", *rows(20)])
    chunks = chunk_paragraphs("a.md", src, max_chars=300)
    assert all(len(chunk.content) <= 300 for chunk in chunks)
    led = [chunk.content for chunk in chunks if "| plan" in chunk.content][wide < 300 :]
    assert len(led) > 2
    assert all(re.match(r"\| h+\u2026 \| Price \|\n\|---\|---\|\n\| plan", part) for part in led)
    whole = "".join(chunk.content for chunk in chunks)
    assert whole.count("h") >= wide  # all of the name is in search once
    assert "plan 19" in chunks[-1].content


def test_every_part_of_a_wide_table_names_its_columns() -> None:
    names = [f"Column number {n:02}" for n in range(25)]
    lines = [names, ["---"] * 25, *([f"{row}/{n}" for n in range(25)] for row in range(40))]
    chunks = chunk_markdown("wide.xlsx", "\n".join(f"| {' | '.join(line)} |" for line in lines))
    assert len(chunks) > 5
    for chunk in chunks:
        assert len(chunk.content) <= 1200
        head = chunk.content.splitlines()[1].strip("| ").split(" | ")
        assert len(head) == 25
        for name, short in zip(names, head, strict=True):
            assert name.startswith(short.rstrip("\u2026"))


def test_a_name_of_a_sheet_is_kept_short() -> None:
    [chunk] = chunk_markdown("a.xlsx", f"<!-- sheet {'x' * 5000} A1:B2 -->\n\nHi.")
    assert chunk.metadata["sheet"] == "x" * 100


def test_a_chunk_knows_its_page_and_never_holds_two() -> None:
    src = "\n\n".join(
        [
            "<!-- page 1 -->",
            "# Leave",
            "On one.",
            "<!-- page 2 -->",
            "On two.",
            "## Days",
            "<!-- page 3 -->",
            "On three.",
            "<!-- sheet The budget B4:F19 -->",
            "On a sheet.",
        ]
    )
    chunks = chunk_markdown("a.pdf", src)
    assert not any("<!--" in chunk.content for chunk in chunks)
    found = {
        chunk.content.splitlines()[-1]: {
            key: chunk.metadata.get(key) for key in ("heading", "page", "sheet", "cells")
        }
        for chunk in chunks
    }
    nothing = {"sheet": None, "cells": None}
    assert found["On one."] == {"heading": "Leave", "page": 1, **nothing}
    assert found["On two."] == {"heading": "Leave", "page": 2, **nothing}
    assert found["On three."] == {"heading": "Days", "page": 3, **nothing}
    assert found["On a sheet."] == {
        "heading": "Days",
        "page": None,
        "sheet": "The budget",
        "cells": "B4:F19",
    }
    assert not any("<!--" in chunk.content for chunk in chunk_paragraphs("a.pdf", src))


@pytest.mark.parametrize(
    ("text", "first"),
    [
        ("a,b\n1,2\n", "| a | b |"),
        ("Part;Price\nHull;1,5\nSail, new;2,5\n", "| Part | Price |"),
        ("a\tb\n1\t2\n", "| a | b |"),
        ("a|b\n1|2\n", "| a | b |"),
        ('"x;y;z","b"\n"p;q;r","c ""d"" e"\n', "| x;y;z | b |"),
        ("Report of 2026\na;b;c\n1;2;3\n", "| Report of 2026 |  |  |"),
        ("one column\nno table\n", "one column"),
        ("", None),
    ],
)
def test_a_csv_file_is_cut_at_its_own_mark(text: str, first: str | None) -> None:
    assert next(iter(csv_to_markdown(text).splitlines()), None) == first


def test_a_csv_file_of_odd_quotes_takes_no_time() -> None:
    began = time.perf_counter()
    for text in (',"a",' + '"' * 400 + "x", '"' * 1_000_000, ',"' * 500_000):
        csv_to_markdown(text)
    assert time.perf_counter() - began < 2  # the first alone took 14 seconds


def test_a_long_line_of_tabs_under_a_heading_row_is_read_at_once() -> None:
    started = time.perf_counter()
    assert TABLE_RULE_RE.match("\t" * 200_000) is None
    assert TABLE_RULE_RE.match("  | --- | :-: |")
    assert time.perf_counter() - started < 5  # it was 12 s, and grew with the square
