"""A Word file as Markdown: headings, lists, tables and footnotes.

It is read as it looks once every change in it is accepted: deleted text and comments are left
out, inserted text is not.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from lxml import etree

from scf_reader.marks import markdown_table, plain
from scf_reader.office import checked

__all__ = ["read"]

_HEADING = re.compile(r"heading (\d)$", re.IGNORECASE)
_FOOTNOTES = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes"
#: Text that was deleted or moved away, notes in the margin, and the copy of a drawing that
#: is kept for older programs.
_LEFT_OUT = frozenset(
    {
        qn("w:del"),
        qn("w:moveFrom"),
        qn("w:delText"),
        qn("w:instrText"),
        "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback",
    }
)
_PARAGRAPH, _TABLE = qn("w:p"), qn("w:tbl")


def read(data: bytes) -> dict[str, Any]:
    document = Document(checked(data, "word/document.xml"))
    styles = _Styles(document)
    blocks: list[str] = []
    in_list = False
    for element in _elements(document.element.body):
        if element.tag == _TABLE:
            block, item = _table(element, document), False
        else:
            block, item = styles.paragraph(element)
        if not block:
            continue
        if item and in_list:  # one list, not a paragraph for each of its items
            blocks[-1] += f"\n{block}"
        else:
            blocks.append(block)
        in_list = item
    blocks += _footnotes(document)
    return {"text": "\n\n".join(blocks), "notes": []}


def _elements(parent: Any) -> Iterator[Any]:
    """The paragraphs and tables under ``parent``, also those inside a content control."""
    for child in parent:
        if child.tag in (_PARAGRAPH, _TABLE):
            yield child
        elif child.tag not in _LEFT_OUT and isinstance(child.tag, str):
            yield from _elements(child)


def _text(element: Any) -> str:
    parts: list[str] = []

    def walk(node: Any) -> None:
        if node.tag in _LEFT_OUT:
            return
        if node.tag == qn("w:t"):
            parts.append(node.text or "")
        elif node.tag == qn("w:tab"):
            parts.append("\t")
        elif node.tag in (qn("w:br"), qn("w:cr")):
            parts.append("\n")
        elif node.tag == qn("w:noBreakHyphen"):
            parts.append("-")
        elif node.tag == qn("w:footnoteReference"):
            parts.append(f"[^{node.get(qn('w:id'))}]")
        elif node.tag != qn("w:pPr"):
            for child in node:
                walk(child)
            if node.tag == _PARAGRAPH and node is not element:  # inside a text box
                parts.append("\n")

    walk(element)
    return plain("".join(parts)).strip()


def _table(element: Any, document: Any) -> str:
    rows = Table(element, document).rows
    return markdown_table([[_text(cell._tc) for cell in row.cells] for row in rows])


class _Styles:
    """What a paragraph is, by its style or its own settings."""

    def __init__(self, document: Any) -> None:
        self._styles = {style.style_id: style for style in document.styles}
        self._levels: dict[tuple[str, str], str] = {}
        try:
            numbering = document.part.numbering_part.element
        except (KeyError, NotImplementedError, AttributeError):  # it has no lists
            return
        kinds = {
            (abstract.get(qn("w:abstractNumId")), level.get(qn("w:ilvl"))): _val(level, "w:numFmt")
            for abstract in numbering.iter(qn("w:abstractNum"))
            for level in abstract.iter(qn("w:lvl"))
        }
        for number in numbering.iter(qn("w:num")):
            of = _val(number, "w:abstractNumId")
            for (abstract, level), kind in kinds.items():
                if abstract == of:
                    self._levels[(number.get(qn("w:numId")), level)] = kind or ""

    def paragraph(self, element: Any) -> tuple[str, bool]:
        """The paragraph as Markdown, and whether it is an item of a list."""
        text = _text(element)
        if not text:
            return "", False
        properties = element.find(qn("w:pPr"))
        chain = list(self._chain(_val(properties, "w:pStyle")))
        level = next(filter(None, map(_heading_level, chain)), 0)
        if level:
            return f"{'#' * level} {' '.join(text.split())}", False
        for holder in (properties, *(style.element.find(qn("w:pPr")) for style in chain)):
            numbered = holder.find(qn("w:numPr")) if holder is not None else None
            if numbered is None:
                continue
            number = _val(numbered, "w:numId")
            if number in (None, "0"):  # a list switched off
                break
            depth = _val(numbered, "w:ilvl") or "0"
            sign = "-" if self._levels.get((number, depth), "bullet") == "bullet" else "1."
            indent = "   " * min(int(depth) if depth.isdigit() else 0, 8)
            return f"{indent}{sign} {' '.join(text.split())}", True
        return text, False

    def _chain(self, style_id: str | None) -> Iterator[Any]:
        """A style, and the ones it is based on."""
        seen = set()
        while style_id is not None and style_id not in seen:
            seen.add(style_id)
            style = self._styles.get(style_id)
            if style is None:
                return
            yield style
            style_id = _val(style.element, "w:basedOn")


def _heading_level(style: Any) -> int:
    name = style.name or ""
    if name.casefold() == "title":
        return 1
    found = _HEADING.fullmatch(name)
    return min(int(found[1]), 6) if found else 0


def _val(parent: Any, tag: str) -> str | None:
    child = parent.find(qn(tag)) if parent is not None else None
    return child.get(qn("w:val")) if child is not None else None


def _footnotes(document: Any) -> list[str]:
    part = next(
        (r.target_part for r in document.part.rels.values() if r.reltype == _FOOTNOTES), None
    )
    if part is None:
        return []
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
    notes = []
    for note in etree.fromstring(part.blob, parser).iter(qn("w:footnote")):
        text = " ".join(_text(note).split())
        if text and note.get(qn("w:type")) in (None, "normal"):  # not the line above them
            notes.append(f"[^{note.get(qn('w:id'))}]: {text}")
    return notes
