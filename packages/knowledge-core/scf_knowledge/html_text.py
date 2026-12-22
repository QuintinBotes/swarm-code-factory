"""The readable text of an HTML page, as Markdown (#777).

Headings, paragraphs, lists, tables, code and links survive. Scripts, styles, frames, form
controls, comments and hidden parts go, with what is in them. Nothing is run or fetched.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from lxml import etree, html

__all__ = ["html_title", "html_to_markdown"]

_DROPPED = frozenset(
    [
        "script",
        "style",
        "template",
        "noscript",
        "iframe",
        "frame",
        "object",
        "embed",
        "applet",
        "svg",
        "math",
        "canvas",
        "audio",
        "video",
        "button",
        "input",
        "select",
        "textarea",
        "datalist",
        "dialog",
        "head",
    ]
)
_BLOCKS = frozenset(
    [
        "address",
        "article",
        "aside",
        "blockquote",
        "body",
        "center",
        "dd",
        "details",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "header",
        "hr",
        "html",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "summary",
        "table",
        "ul",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "tbody",
        "thead",
        "tfoot",
        "tr",
        "td",
        "th",
        "caption",
    ]
)
_HIDDEN_STYLE = re.compile(r"(?i)(display\s*:\s*none|visibility\s*:\s*hidden)")
_SPACE = re.compile(r"[ \t\r\n\f\v]+")
#: A wider table, or one that is mostly empty once its rows are as long as each other, is
#: written as plain lines: a small page must not become a huge text.
_MAX_COLUMNS = 100
_MAX_FILL = 4
#: Lists and quotes inside each other this deep are no longer indented, for the same reason.
_MAX_NESTED = 8


def _parse(source: str | bytes, charset: str | None = None) -> html.HtmlElement | None:
    """The page's root. Bytes with no ``charset`` are read as UTF-8, else as the page says."""
    if isinstance(source, bytes):
        try:
            source = source.decode(charset or "utf-8")
        except (UnicodeDecodeError, LookupError):
            charset = None
    if isinstance(source, str):
        # As bytes: lxml refuses text that declares an encoding. XML has no NUL or surrogate.
        source, charset = source.replace("\0", "").encode("utf-8", "ignore"), "utf-8"
    if not source.strip():
        return None
    try:
        parser = html.HTMLParser(encoding=charset, no_network=True, remove_comments=True)
        return html.document_fromstring(source, parser=parser)
    except (etree.ParserError, etree.XMLSyntaxError):
        return None


def html_title(source: str | bytes, charset: str | None = None) -> str | None:
    """The page's own title, if it has one."""
    root = _parse(source, charset)
    title = _flat(root.findtext(".//title") or "") if root is not None else ""
    return title or None


def html_to_markdown(source: str | bytes, charset: str | None = None) -> str:
    """``source``'s readable text; empty when there is none."""
    root = _parse(source, charset)
    if root is None:
        return ""
    return "\n\n".join(_blocks(root)).strip()


def _flat(text: str) -> str:
    return _SPACE.sub(" ", text).strip()


def _shown(element: html.HtmlElement) -> bool:
    if not isinstance(element.tag, str):  # a comment or a processing instruction
        return False
    return not (
        element.tag in _DROPPED
        or "hidden" in element.attrib
        or element.get("aria-hidden") == "true"
        or _HIDDEN_STYLE.search(element.get("style") or "")
    )


def _has_block(element: html.HtmlElement) -> bool:
    return any(child.tag in _BLOCKS for child in element.iterdescendants(etree.Element))


def _inline(element: html.HtmlElement) -> str:
    """What stands in ``element``, on one line but for its line breaks."""
    if element.tag == "br":
        return "\n"
    parts = [element.text or ""]
    for child in element:
        if _shown(child):
            parts.append(_inline(child))
        parts.append(child.tail or "")
    text = "".join(parts)
    if element.tag in ("code", "kbd", "samp") and (code := _flat(text)):
        return f"`{code}`"
    href = (element.get("href") or "").strip() if element.tag == "a" else ""
    label = _flat(text)
    if label and href.lower().startswith(("http://", "https://")) and label != href:
        return f"[{label}]({href})"
    return text


def _lines(text: str) -> str:
    return "\n".join(line for part in text.split("\n") if (line := _flat(part)))


def _blocks(element: html.HtmlElement) -> Iterator[str]:
    """``element``'s contents as Markdown blocks, in order."""
    inline = [_source_space(element.text)]

    def flush() -> Iterator[str]:
        if text := _lines("".join(inline)):
            yield text
        inline.clear()

    for child in element:
        if _shown(child):
            if child.tag in _BLOCKS or _has_block(child):
                yield from flush()
                yield from _block(child)
            else:
                inline.append(_inline(child) if child.tag != "br" else "\n")
        inline.append(_source_space(child.tail))
    yield from flush()


def _source_space(text: str | None) -> str:
    """A line break in the source is a space; only ``<br>`` breaks a line."""
    return _SPACE.sub(" ", text or "")


def _block(element: html.HtmlElement) -> Iterator[str]:
    tag = element.tag
    if len(tag) == 2 and tag[0] == "h" and tag[1] in "123456":
        if text := _flat(_inline(element)):
            yield f"{'#' * int(tag[1])} {text}"
    elif tag == "pre":
        if (code := element.text_content().strip("\n")).strip():
            yield f"```\n{code}\n```"
    elif tag in ("ul", "ol", "blockquote") and _nested(element) >= _MAX_NESTED:
        yield from _blocks(element)
    elif tag in ("ul", "ol"):
        if items := list(_items(element)):
            yield "\n".join(items)
    elif tag == "table" and (table := _table(element)):
        yield table
    elif tag == "blockquote":
        yield from (_prefixed(block, "> ") for block in _blocks(element))
    else:
        yield from _blocks(element)


def _nested(element: html.HtmlElement) -> int:
    return sum(1 for _ in element.iterancestors("ul", "ol", "blockquote"))


def _prefixed(text: str, prefix: str) -> str:
    return "\n".join(f"{prefix}{line}".rstrip() for line in text.split("\n"))


def _items(element: html.HtmlElement) -> Iterator[str]:
    number = 0
    for child in element:
        if not _shown(child):
            continue
        blocks = list(_blocks(child)) if child.tag == "li" else list(_block(child))
        if not blocks:
            continue
        number += 1
        mark = f"{number}. " if element.tag == "ol" else "- "
        first, *rest = "\n".join(blocks).split("\n")
        yield "\n".join([mark + first, *(" " * len(mark) + line for line in rest)])


def _table(element: html.HtmlElement) -> str | None:
    """A Markdown table, its first row the headings; ``None`` for one that only lays out a page."""
    if element.find(".//table") is not None:
        return None
    rows: list[list[str]] = []
    for row in element.iter("tr"):
        if not _shown(row):
            continue
        cells = [cell for cell in row if cell.tag in ("td", "th") and _shown(cell)]
        if cells:
            rows.append(
                [" ".join(_blocks(c)).replace("\n", " ").replace("|", "\\|") for c in cells]
            )
    width = max(map(len, rows), default=0)
    if width < 2:
        return None
    caption = _flat(element.findtext("caption") or "")
    if width > _MAX_COLUMNS or width * len(rows) > _MAX_FILL * sum(map(len, rows)):
        lines = [" | ".join(row) for row in rows]
    else:
        lines = ["| " + " | ".join(row + [""] * (width - len(row))) + " |" for row in rows]
        lines.insert(1, "|" + " --- |" * width)
    return "\n".join([*([caption, ""] if caption else []), *lines])
