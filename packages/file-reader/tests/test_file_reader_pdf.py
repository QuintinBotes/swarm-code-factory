"""A PDF read as a person reads it. Every file here is made by the test."""

from __future__ import annotations

import pytest

from scf_reader.kinds import Refused
from scf_reader.marks import markdown_table
from scf_reader.pdf import read

Line = tuple[float, float, str]

SENTENCES = [
    "The first column goes on here,",
    "with lines that are all nearly",
    "as wide as the column they are",
    "in, so that they make one long",
    "paragraph.",
]


def pdf(*pages: list[Line], extra: str = "", drawn: str = "", size: int = 10) -> bytes:
    """Pages of ``(x, y from the top, text)`` in Helvetica, and what is ``drawn`` on each."""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", ""]
    objects.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    kids = []
    for lines in pages:
        texts = "".join(
            f"BT /F1 {size} Tf {x} {800 - y} Td ({text}) Tj ET\n" for x, y, text in lines
        )
        content = drawn + texts
        objects.append(f"<< /Length {len(content)} >>\nstream\n{content}endstream")
        objects.append(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] "
            f"/Contents {len(objects)} 0 R /Resources << /Font << /F1 3 0 R >> >> >>"
        )
        kids.append(f"{len(objects)} 0 R")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offsets = "%PDF-1.7\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n"
    table = "".join(f"{offset:010} 00000 n \n" for offset in offsets)
    return (
        f"{out}xref\n0 {len(objects) + 1}\n0000000000 65535 f \n{table}"
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R {extra} >>\n"
        f"startxref\n{len(out)}\n%%EOF\n"
    ).encode("latin-1")


def column(x: float, top: float, lines: list[str]) -> list[Line]:
    return [(x, top + 12 * number, line) for number, line in enumerate(lines)]


def test_each_page_starts_with_its_number() -> None:
    found = read(pdf([(50, 100, "On one.")], [(50, 100, "On two.")]))
    assert found == {
        "text": "<!-- page 1 -->\n\nOn one.\n\n<!-- page 2 -->\n\nOn two.",
        "notes": [],
        "scanned": 0,
    }


def test_lines_of_a_paragraph_are_joined_and_a_gap_starts_another() -> None:
    lines = [*column(50, 100, SENTENCES), (50, 190, "Another one.")]
    assert read(pdf(lines))["text"].split("\n\n")[1:] == [" ".join(SENTENCES), "Another one."]


def test_a_word_cut_at_the_end_of_a_line_is_whole_again() -> None:
    lines = column(50, 100, ["This sentence has a very exam-", "ple of it."])
    assert "a very example of it." in read(pdf(lines))["text"]


def test_two_columns_are_read_one_after_the_other() -> None:
    title = [(50, 60, "A title that stands over both columns of this page and is wide enough to")]
    right = [line.replace("first", "other") for line in SENTENCES]
    # Sent row by row, as many programs write them.
    rows = sorted(column(50, 100, SENTENCES) + column(320, 100, right), key=lambda line: line[1])
    assert read(pdf(title + rows))["text"].split("\n\n")[2:] == [
        " ".join(SENTENCES),
        " ".join(right),
    ]


def test_a_title_between_columns_ends_what_is_above_it() -> None:
    across = "What follows is another part of the page, whose title is as wide as both columns"
    lines = (
        column(50, 100, SENTENCES)
        + column(320, 100, SENTENCES)
        + [(50, 200, across)]
        + column(50, 230, SENTENCES)
        + column(320, 230, SENTENCES)
    )
    joined = " ".join(SENTENCES)
    assert read(pdf(lines))["text"].split("\n\n")[1:] == [joined, joined, across, joined, joined]


def test_names_and_their_values_are_read_across() -> None:
    names = ["Name", "Street", "Town", "Country", "Phone"]
    values = ["Ada", "Main 1", "Delft", "NL", "12"]
    lines = column(50, 100, names) + column(320, 100, values)
    assert "Name  Ada\nStreet  Main 1" in read(pdf(lines))["text"]


def test_one_wide_row_does_not_pad_every_other() -> None:
    rows = [["a"]] * 1000 + [["b"] * 90]
    assert markdown_table(rows).splitlines()[0] == "a"
    assert len(markdown_table(rows)) < 4000
    assert markdown_table([["a"], ["b", "c"]]).splitlines()[0] == "| a |  |"


def test_a_ruled_table_becomes_a_markdown_table() -> None:
    drawn = "".join(f"50 {y} m 350 {y} l S\n" for y in (700, 680, 660)) + "".join(
        f"{x} 700 m {x} 660 l S\n" for x in (50, 200, 350)
    )
    lines = [
        (50, 80, "Before."),
        (55, 113, "Plan"),
        (205, 113, "Price"),
        (55, 133, "Small"),
        (205, 133, "10"),
        (50, 170, "After."),
    ]
    assert read(pdf(lines, drawn=drawn))["text"].split("\n\n")[1:] == [
        "Before.",
        "| Plan | Price |\n| --- | --- |\n| Small | 10 |",
        "After.",
    ]


def test_what_repeats_at_the_edge_of_each_page_is_left_out() -> None:
    pages = [
        [(50, 30, "The handbook"), (50, 300, f"Text {n}."), (280, 780, f"Page {n} of 4")]
        for n in range(1, 5)
    ]
    text = read(pdf(*pages))["text"]
    assert "handbook" not in text
    assert "of 4" not in text
    assert "Text 3." in text


def test_text_cannot_write_a_mark_of_its_own() -> None:
    text = read(pdf([(50, 100, "<!-- page 9 --> hello")]))["text"]
    assert text.count("<!--") == 1


def test_a_page_without_text_is_named_and_a_scan_is_refused() -> None:
    assert read(pdf([(50, 100, "Hi.")], []))["notes"] == ["no text on page 2"]
    with pytest.raises(Refused, match="looks like a scan"):
        read(pdf([], []))


def test_a_locked_file_is_refused_with_that_reason() -> None:
    lock = (
        f"/Encrypt << /Filter /Standard /V 1 /R 2 /O <{'11' * 32}> /U <{'22' * 32}> /P -4 >> "
        f"/ID [<{'33' * 16}> <{'33' * 16}>]"
    )
    with pytest.raises(Refused, match="locked with a password"):
        read(pdf([(50, 100, "Secret.")], extra=lock))


def test_too_many_pages_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("scf_reader.pdf.MAX_PAGES", 1)
    with pytest.raises(Refused, match="more than 1 pages"):
        read(pdf([(50, 100, "a")], [(50, 100, "b")]))
