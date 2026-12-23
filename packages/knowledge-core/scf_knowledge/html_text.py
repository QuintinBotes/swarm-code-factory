"""The readable text of an HTML page, as Markdown (#777).

Headings, paragraphs, lists, tables, code and links survive. Scripts, styles, frames, form
controls, comments and hidden parts go, with what is in them. Nothing is run or fetched.

A page is read whole or not at all: :class:`HtmlRefused` says why not.
"""

from __future__ import annotations

import codecs
import re
from collections.abc import Iterator
from typing import NamedTuple

from lxml import etree, html

__all__ = ["HtmlPage", "HtmlRefused", "decoded", "html_to_markdown", "read_html"]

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


#: More attributes in one tag than any page has; the parser's time grows with their square.
_MAX_ATTRIBUTES = 3_000
_MAX_ALL_ATTRIBUTES = 1_000_000
#: Both read a page whose white space is one blank at a time.
_ATTRIBUTE = re.compile(r"""[ /]*[^ />][^ />=]*(?: ?= ?(?:"[^"]*"|'[^']*'|[^ >]*))?""")
_TAG = re.compile(r"<[a-zA-Z][^ />]*")
_SCRIPT = re.compile(r"(?i)<script(?=[\s/>])[^<>]*>")
_SCRIPT_END = re.compile(r"(?i)</script")
_CHARSET = re.compile(rb"""(?i)charset\s*=\s*["']?([\w.:-]+)""")
#: Python has these, no page does, and one of them is slow on purpose-made text.
_NO_CHARSETS = ("idna", "punycode", "raw-unicode-escape", "unicode-escape")


class HtmlRefused(ValueError):
    """The page can't be read whole; the message says why."""


class HtmlPage(NamedTuple):
    """``text`` is Markdown, and empty when the page has none."""

    title: str | None
    text: str


def decoded(source: bytes, charset: str | None = None) -> str:
    """``source`` in ``charset``, or in UTF-8 when nobody knows that one; never an error."""
    try:
        if codecs.lookup(charset or "utf-8").name not in _NO_CHARSETS:
            return source.decode(charset or "utf-8", "replace")
    except (LookupError, UnicodeError):
        pass
    return source.decode("utf-8", "replace")


def _as_text(source: bytes, charset: str | None) -> str:
    """Bytes with no ``charset`` are read as UTF-8, else as the page says."""
    if charset is None:
        try:
            return source.decode("utf-8")
        except UnicodeDecodeError:
            named = _CHARSET.search(source[:4096])
            charset = named[1].decode("ascii", "ignore") if named else "cp1252"
            if source.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
                charset = "utf-16"
    return decoded(source, charset)


def _without_scripts(source: str) -> str:
    """Nothing of them is kept, and what is in them can look like tags."""
    parts, at = [], 0
    while (start := _SCRIPT.search(source, at)) and (
        end := _SCRIPT_END.search(source, start.end())
    ):
        parts += [source[at : start.start()], "<script>"]
        at = end.start()
    return "".join([*parts, source[at:]])


def _check_attributes(source: str) -> None:
    """Refuse what the parser would take minutes for."""
    source = " ".join(source.split())
    total = 0
    # How many attributes follow a place, so that a page of tags inside tags is read once.
    known: dict[int, int] = {}
    # Each start of a tag, also one inside another's quotes: the parser may see that otherwise.
    for tag in _TAG.finditer(source):
        at, places = tag.end(), []
        while at not in known and (found := _ATTRIBUTE.match(source, at)):
            places.append(at)
            at = found.end()
            if len(places) > _MAX_ATTRIBUTES:
                break
        count = known.setdefault(at, 0)
        for place in reversed(places):
            count += 1
            known[place] = count
        if count > _MAX_ATTRIBUTES:
            raise HtmlRefused(f"a tag has more than {_MAX_ATTRIBUTES:,} attributes")
        total += count
        if total > _MAX_ALL_ATTRIBUTES:
            raise HtmlRefused("its tags have too many attributes")


def _parse(source: str | bytes, charset: str | None = None) -> html.HtmlElement | None:
    if isinstance(source, bytes):
        source = _as_text(source, charset)
    source = _without_scripts(source.replace("\0", ""))
    if not source.strip():
        return None
    _check_attributes(source)
    # As bytes: lxml refuses text that declares an encoding. XML has no surrogate.
    parser = html.HTMLParser(encoding="utf-8", no_network=True, remove_comments=True)
    try:
        root = html.document_fromstring(source.encode("utf-8", "ignore"), parser=parser)
    except (etree.ParserError, etree.XMLSyntaxError):
        root = None
    if any(error.type == etree.ErrorTypes.ERR_RESOURCE_LIMIT for error in parser.error_log):
        raise HtmlRefused("its tags are nested too deeply")  # the parser stopped there
    return root


def read_html(source: str | bytes, charset: str | None = None) -> HtmlPage:
    """The page's own title, if it has one, and its readable text."""
    root = _parse(source, charset)
    if root is None:
        return HtmlPage(None, "")
    title = _flat(root.findtext(".//title") or "")
    return HtmlPage(title or None, "\n\n".join(_blocks(root)).strip())


def html_to_markdown(source: str | bytes, charset: str | None = None) -> str:
    """``source``'s readable text; empty when there is none."""
    return read_html(source, charset).text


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


def _outermost(element: html.HtmlElement, *tags: str) -> Iterator[html.HtmlElement]:
    """What is shown of ``tags``, but not what is inside another one of them."""
    for child in element:
        if _shown(child):
            if child.tag in tags:
                yield child
            else:
                yield from _outermost(child, *tags)


def _table(element: html.HtmlElement) -> str | None:
    """A Markdown table, its first row the headings; ``None`` for one that only lays out a page."""
    if element.find(".//table") is not None:
        return None
    rows: list[list[str]] = []
    for row in _outermost(element, "tr"):
        cells = list(_outermost(row, "td", "th"))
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
