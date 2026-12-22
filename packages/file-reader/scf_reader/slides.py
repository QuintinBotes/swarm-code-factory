"""A PowerPoint file as Markdown: a part for each slide, with its title, text, tables and notes."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER

from scf_reader.kinds import Refused
from scf_reader.marks import left_out, markdown_table, plain
from scf_reader.office import checked

__all__ = ["MAX_SLIDES", "read"]

MAX_SLIDES = 500
#: What is on every slide.
_REPEATED = (PP_PLACEHOLDER.DATE, PP_PLACEHOLDER.FOOTER, PP_PLACEHOLDER.SLIDE_NUMBER)
#: Where the text of a slide is: in PowerPoint its paragraphs are the points of a list.
_POINTS = (PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT, PP_PLACEHOLDER.VERTICAL_BODY)


def read(data: bytes) -> dict[str, Any]:
    slides = list(Presentation(checked(data, "ppt/presentation.xml")).slides)
    if len(slides) > MAX_SLIDES:
        raise Refused(f"it has more than {MAX_SLIDES} slides")
    parts: list[str] = []
    hidden = 0
    for number, slide in enumerate(slides, start=1):
        if slide._element.get("show") in ("0", "false"):
            hidden += 1
            continue
        blocks = _slide(slide)
        if blocks:
            parts += [f"<!-- slide {number} -->", *blocks]
    if not parts:
        raise Refused("there is no text in it")
    return {"text": "\n\n".join([*parts, *left_out(hidden, "slide")]), "notes": []}


def _slide(slide: Any) -> list[str]:
    title = slide.shapes.title
    heading = " ".join(plain(title.text_frame.text).split()) if title is not None else ""
    blocks = [f"## {heading}"] if heading else []
    for shape in _in_order(slide.shapes):
        if title is not None and shape.shape_id == title.shape_id:
            continue
        kind = shape.placeholder_format.type if shape.is_placeholder else None
        if kind in _REPEATED:
            continue
        if getattr(shape, "has_table", False):
            rows = [[cell.text for cell in row.cells] for row in shape.table.rows]
            blocks.append(markdown_table(rows))
        elif shape.has_text_frame:
            blocks.append(_text(shape.text_frame, points=kind in _POINTS))
    if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
        said = _text(slide.notes_slide.notes_text_frame, points=False)
        blocks += [f"Notes: {said}"] if said else []
    return [block for block in blocks if block]


def _in_order(shapes: Any) -> Iterator[Any]:
    """From top to bottom, then left to right; what is in a group stays together."""
    for shape in sorted(shapes, key=lambda shape: (shape.top or 0, shape.left or 0)):
        if hasattr(shape, "shapes"):
            yield from _in_order(shape.shapes)
        else:
            yield shape


def _text(frame: Any, *, points: bool) -> str:
    said = [(p.level, " ".join(plain(p.text).split())) for p in frame.paragraphs]
    said = [(level, text) for level, text in said if text]
    if points and len(said) > 1:
        return "\n".join(f"{'   ' * level}- {text}" for level, text in said)
    return "\n\n".join(text for _, text in said)
