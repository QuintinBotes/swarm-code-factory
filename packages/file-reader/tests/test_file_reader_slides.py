"""A PowerPoint file as Markdown. Every file here is made by the test."""

from __future__ import annotations

import io
from typing import Any

import pytest
from pptx import Presentation
from pptx.util import Inches

from scf_reader.kinds import Refused
from scf_reader.slides import read


def saved(deck: Any) -> bytes:
    out = io.BytesIO()
    deck.save(out)
    return out.getvalue()


def slide(deck: Any, title: str, *points: tuple[str, int]) -> Any:
    made = deck.slides.add_slide(deck.slide_layouts[1])
    made.shapes.title.text = title
    frame = made.placeholders[1].text_frame
    for index, (text, level) in enumerate(points):
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        paragraph.text, paragraph.level = text, level
    return made


def box(shapes: Any, text: str, left: float, top: float) -> None:
    shapes.add_textbox(Inches(left), Inches(top), Inches(1), Inches(1)).text_frame.text = text


def test_each_slide_has_its_number_title_points_table_and_notes() -> None:
    deck = Presentation()
    slide(deck, "Plans", ("Hire a pilot", 0), ("before May", 1))
    second = slide(deck, "Prices", ("All in euro", 0))
    table = second.shapes.add_table(2, 2, 0, Inches(6), Inches(4), Inches(1)).table
    for (row, column), text in {(0, 0): "Part", (0, 1): "Price", (1, 0): "Hull"}.items():
        table.cell(row, column).text = text
    table.cell(1, 1).text = "10 | 12"
    second.notes_slide.notes_text_frame.text = "Ask <!-- slide 9 --> first."

    assert read(saved(deck))["text"] == (
        "<!-- slide 1 -->\n\n## Plans\n\n- Hire a pilot\n   - before May\n\n"
        "<!-- slide 2 -->\n\n## Prices\n\nAll in euro\n\n"
        "| Part | Price |\n| --- | --- |\n| Hull | 10 \\| 12 |\n\n"
        "Notes: Ask <! -- slide 9 --> first."
    )


def test_text_is_read_from_top_to_bottom_and_a_group_stays_together() -> None:
    deck = Presentation()
    made = deck.slides.add_slide(deck.slide_layouts[6])
    box(made.shapes, "last", 1, 5)
    box(made.shapes, "right", 4, 1)
    box(made.shapes, "left", 1, 1)
    group = made.shapes.add_group_shape()
    box(group.shapes, "group b", 5, 3)
    box(group.shapes, "group a", 1, 3)
    text = read(saved(deck))["text"]
    assert text.split("\n\n")[1:] == ["left", "right", "group a", "group b", "last"]


def test_a_hidden_slide_is_left_out_and_the_numbers_stay() -> None:
    deck = Presentation()
    for name in ("One", "Secret", "Three"):
        slide(deck, name)
    deck.slides[1]._element.set("show", "0")
    text = read(saved(deck))["text"]
    assert "Secret" not in text and "<!-- slide 3 -->\n\n## Three" in text
    assert text.endswith("_1 hidden slide left out._")


def test_one_without_text_or_with_too_many_slides_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[6])
    with pytest.raises(Refused, match="no text"):
        read(saved(deck))
    monkeypatch.setattr("scf_reader.slides.MAX_SLIDES", 0)
    with pytest.raises(Refused, match="more than 0 slides"):
        read(saved(deck))
