"""Web pages and feeds as knowledge sources (#778).

Each is a :class:`~scf_knowledge.mcp_indexer.McpResourceFetcher`, so its passages, its ledger
and its errors are those of an MCP sync. A page is one document. A feed has one for each
entry, and never says that one is gone: a feed only lists its newest.

A custom feed is JSON: ``{"items": [{"id", "title", "url", "updated", and "text", "markdown"
or "html"}], "next"}`` (docs/integrations/custom-feed.md).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit

from lxml import etree

from scf_db.models import KnowledgeSource
from scf_db.models.enums import KnowledgeSourceKind
from scf_knowledge.fetch import Fetched, FetchError, Robots, WebClient
from scf_knowledge.html_text import HtmlRefused, decoded, html_to_markdown, read_html
from scf_knowledge.mcp_chunking import McpResourceSnapshot
from scf_knowledge.mcp_indexer import ResourceRef, ledger_token, server_token
from scf_knowledge.text import storable

__all__ = [
    "BOARD_TRACKERS",
    "DRIVES",
    "WEB_FORMATS",
    "Entry",
    "FeedFetcher",
    "PageFetcher",
    "board_tracker",
    "drive_kind",
    "parse_feed",
    "parse_json_feed",
    "read_by_fetcher",
    "web_fetcher",
    "web_format",
]

#: What ``config.format`` of a ``url`` source can be.
WEB_FORMATS = ("page", "feed", "json_feed")

#: The boards read with the key they were connected with; GitHub's is ``sync.sync_tracker``.
BOARD_TRACKERS = ("gitlab", "jira")

#: What ``config.connector`` of a shared drive or cloud storage can be (``scf_knowledge.drives``).
DRIVES = ("webdav", "s3", "notion", "gdrive")

#: The most text one page or entry may be, as for a synced file.
MAX_PAGE_BYTES = 1_000_000
#: A feed carries many entries.
MAX_FEED_BYTES = 10_000_000
#: The most all the pages of one feed may be together.
MAX_ALL_FEED_BYTES = 50_000_000
#: A longer address is left out: it is kept with every passage.
MAX_URL = 2_000
#: The most entries' pages one sync reads, where the feed itself has only their summaries.
MAX_ENTRY_PAGES = 50
#: The most pages of one custom feed that a sync follows.
MAX_FEED_PAGES = 200

_TEXT_TYPES = ("text/plain", "text/markdown", "text/x-markdown")
_HTML_TYPES = ("text/html", "application/xhtml+xml")

#: The change token kept for a document, by its uri.
Known = Callable[[str], str | None]


def web_format(source: KnowledgeSource) -> str | None:
    """Which kind of web source ``source`` is, if it is one."""
    found = (source.config or {}).get("format")
    return found if source.kind == KnowledgeSourceKind.URL and found in WEB_FORMATS else None


def board_tracker(source: KnowledgeSource) -> str | None:
    """The kind of connected board whose issues ``source`` is, if it is one (#780)."""
    found = (source.config or {}).get("tracker")
    return found if source.kind == KnowledgeSourceKind.URL and found in BOARD_TRACKERS else None


def drive_kind(source: KnowledgeSource) -> str | None:
    """The kind of shared drive or cloud storage ``source`` is, if it is one (#780)."""
    found = (source.config or {}).get("connector")
    return found if source.kind == KnowledgeSourceKind.URL and found in DRIVES else None


def read_by_fetcher(source: KnowledgeSource) -> bool:
    """Whether the worker reads ``source`` from its id alone, by a fetcher of its own."""
    return any(kind(source) is not None for kind in (web_format, board_tracker, drive_kind))


def _short(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:32]


def _token(answer: Fetched) -> str | None:
    """``ETag`` and ``Last-Modified``, as the ledger keeps them; none if there is neither."""
    pair = [answer.headers.get("etag"), answer.headers.get("last-modified")]
    token = json.dumps(pair)
    return token if any(pair) and len(token) <= 400 else None


def _conditional(token: str | None) -> dict[str, str]:
    """The headers that ask for an answer only if it changed since ``token``."""
    try:
        etag, modified = json.loads(token or "[null, null]")
    except ValueError:  # a token of another kind
        return {}
    headers = {"if-none-match": etag, "if-modified-since": modified}
    return {name: value for name, value in headers.items() if isinstance(value, str)}


def _readable(answer: Fetched) -> tuple[str | None, str]:
    """A page's title and its text, as Markdown."""
    if answer.mime_type in _HTML_TYPES or (
        not answer.mime_type and answer.body.lstrip()[:1] == b"<"
    ):
        try:
            page = read_html(answer.body, answer.charset)
        except HtmlRefused as exc:
            raise FetchError(f"it can't be read: {exc}") from exc
        if len(page.text.encode()) > MAX_PAGE_BYTES:
            raise FetchError(f"its text is larger than {MAX_PAGE_BYTES:,} bytes")
        return page
    if answer.mime_type in _TEXT_TYPES or not answer.mime_type:
        return None, decoded(answer.body, answer.charset).replace("\0", "")
    raise FetchError(f"it is not a page of text but {answer.mime_type[:100]}")


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


class PageFetcher:
    """One web page: its text, if it changed.

    ``state`` is the host that the text came from, kept by the caller after a sync that
    succeeded: a page that begins to redirect to a login elsewhere doesn't replace it.
    """

    #: Its list is the whole source.
    partial = False

    def __init__(
        self, client: WebClient, robots: Robots, url: str, known: Known, *, state: str | None = None
    ) -> None:
        self._client, self._robots, self._url, self._known = client, robots, url, known
        self.state = state
        self._text: tuple[str | None, str] = (None, "")
        self.skipped: list[tuple[str, str]] = []

    def list_resources(
        self, *, namespaces: list[str] | None, cursor: str | None
    ) -> tuple[list[ResourceRef], str | None]:
        token = self._known(self._url)
        answer = self._client.get(
            self._url,
            max_bytes=MAX_PAGE_BYTES,
            headers=_conditional(token),
            check=self._robots.check,
        )
        host = _host(answer.url)
        if self.state and host not in (self.state, _host(self._url)):
            raise FetchError(
                f"it leads to {host} now, so its earlier text is kept; "
                "add the new address as a source if the page moved there"
            )
        self.state = host
        if answer.not_modified:
            return [ResourceRef(uri=self._url, url=self._url, change_token=token)], None
        self._text = _readable(answer)
        if not self._text[1].strip():
            raise FetchError(
                "the page has no text of its own: one that shows it with a script can't be read"
            )
        return [ResourceRef(uri=self._url, url=self._url, change_token=_token(answer))], None

    def read_resource(self, uri: str) -> McpResourceSnapshot:
        title, text = self._text
        return McpResourceSnapshot(
            uri=uri,
            content=text,
            connection_slug="",
            mime_type="text/markdown",
            title=title,
            url=self._url,
        )


@dataclass(frozen=True)
class Entry:
    """One entry of a feed. ``text`` is Markdown; ``whole`` is false for a mere summary."""

    id: str
    title: str
    url: str | None
    text: str
    updated: str
    whole: bool

    @property
    def uri(self) -> str:
        """What the ledger and the passages know it by."""
        return self.id if len(self.id) <= 900 else f"entry:{_short(self.id)}"

    @property
    def token(self) -> str:
        """Another one when the entry changed, also when its feed doesn't say so."""
        return f"{self.updated[:100]}|{_short(f'{self.title}\0{self.text}\0{self.url}')}"


class FeedFetcher:
    """The entries of an RSS or Atom feed, or of a custom JSON one.

    ``state`` is what the feed's own ``ETag`` was: kept by the caller after a sync that
    succeeded, so that a feed that didn't change isn't read again by the same chunker.
    """

    #: What a feed no longer lists isn't gone.
    partial = True

    def __init__(
        self,
        client: WebClient,
        robots: Robots,
        url: str,
        known: Known,
        *,
        custom: bool,
        state: str | None = None,
    ) -> None:
        self._client, self._robots, self._url, self._known = client, robots, url, known
        self._custom = custom
        self._entries: dict[str, Entry] = {}
        self._pages_left = MAX_ENTRY_PAGES
        self._feeds_read = 0
        self._bytes_left = MAX_ALL_FEED_BYTES
        self._last = state
        self.state: str | None = None
        self.skipped: list[tuple[str, str]] = []

    def list_resources(
        self, *, namespaces: list[str] | None, cursor: str | None
    ) -> tuple[list[ResourceRef], str | None]:
        url = cursor or self._url
        self._feeds_read += 1
        if self._feeds_read > MAX_FEED_PAGES:
            raise FetchError(f"the feed has more than {MAX_FEED_PAGES} pages")
        answer = self._client.get(
            url,
            max_bytes=MAX_FEED_BYTES,
            headers=_conditional(server_token(self._last)) if cursor is None else None,
            check=self._robots.check,
        )
        self._bytes_left -= len(answer.body)
        if self._bytes_left < 0:
            raise FetchError(f"the feed has more than {MAX_ALL_FEED_BYTES:,} bytes")
        if answer.not_modified:
            self.state = self._last
            return [], None
        entries, following, wrong = (
            parse_json_feed(answer.body, answer.url)
            if self._custom
            else parse_feed(answer.body, answer.url)
        )
        for item, reason in wrong:  # one bad item stops no other
            self._skip(item, reason)
        refs = []
        for entry in entries:
            if entry.uri in self._entries:
                continue
            if len(entry.text.encode()) > MAX_PAGE_BYTES:
                self._skip(entry.url or entry.uri, "too_large")
                continue
            if not entry.whole and entry.url and self._known(entry.uri) != entry.token:
                if self._pages_left == 0:  # the next sync finds that it doesn't have it yet
                    self._skip(entry.url, "too_many_pages")
                    continue
                self._pages_left -= 1
            self._entries[entry.uri] = entry
            refs.append(ResourceRef(uri=entry.uri, url=entry.url, change_token=entry.token))
        if cursor is None and following is None and not self.skipped:
            self.state = ledger_token(_token(answer))
        return refs, following

    def read_resource(self, uri: str) -> McpResourceSnapshot:
        entry = self._entries[uri]
        text, partial = entry.text, False
        if not entry.whole and entry.url:
            try:
                page = self._client.get(
                    entry.url, max_bytes=MAX_PAGE_BYTES, check=self._robots.check
                )
                text = _readable(page)[1].strip() or text
            except FetchError as exc:
                # shortcut: tried again at every sync, so 50 pages that never can be read
                # leave no room for older entries; count the tries when a feed does that.
                partial = True
                self._skip(entry.url, str(exc))
        return McpResourceSnapshot(
            uri=uri,
            content=f"# {entry.title}\n\n{text}" if entry.title else text,
            connection_slug="",
            mime_type="text/markdown",
            title=entry.title or None,
            url=entry.url,
            partial=partial,
        )

    def _skip(self, url: str, reason: str) -> None:
        self.skipped.append((url, reason))
        self.state = None


def web_fetcher(
    source: KnowledgeSource, client: WebClient, known: Known
) -> PageFetcher | FeedFetcher:
    """What reads ``source``; it must be a web source."""
    robots = Robots(client)
    state = (source.config or {}).get("feed_state")  # a page's as well
    if web_format(source) == "page":
        return PageFetcher(client, robots, source.uri, known, state=state)
    return FeedFetcher(
        client,
        robots,
        source.uri,
        known,
        custom=web_format(source) == "json_feed",
        state=state,
    )


# --- what a feed says ------------------------------------------------------ #

#: The entries of a feed, the address of its next page, and what is left out with the reason.
Parsed = tuple[list[Entry], str | None, list[tuple[str, str]]]


def _link(base: str, href: str | None) -> str | None:
    """``href`` as a whole web address, if it is one."""
    try:
        url = urljoin(base, (href or "").strip())
        parts = urlsplit(url)
    except ValueError:
        return None
    web = parts.scheme in ("http", "https") and parts.netloc
    return url if href and web and len(url) <= MAX_URL else None


def _name(element: etree._Element) -> str:
    return etree.QName(element).localname if isinstance(element.tag, str) else ""


def _child(element: etree._Element, *names: str) -> etree._Element | None:
    """The first child by one of ``names``, in their order, whatever its namespace."""
    for name in names:
        for child in element:
            if _name(child) == name:
                return child
    return None


def _text(element: etree._Element | None) -> str:
    return "".join(map(str, element.itertext())).strip() if element is not None else ""


def _converted(html: str) -> str:
    """HTML of a feed as Markdown; asked first how large it is, for there may be thousands."""
    if len(html.encode("utf-8", "replace")) > MAX_PAGE_BYTES:
        raise HtmlRefused("too_large")
    return html_to_markdown(html)


def _markup(element: etree._Element) -> str:
    """An Atom text construct as Markdown."""
    kind = (element.get("type") or "text").lower()
    if kind == "xhtml":
        return _converted(etree.tostring(element, encoding="unicode", with_tail=False))
    return _converted(_text(element)) if "html" in kind else _text(element)


def parse_feed(body: bytes, url: str) -> Parsed:
    """An RSS (0.9x, 1.0, 2.0) or Atom feed, which has no next page."""
    # The settings of scf_api.sso's parse_xml_hardened: no entity, no DTD, nothing fetched.
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        huge_tree=False,
    )
    try:
        root = etree.fromstring(body, parser=parser)
    except (etree.XMLSyntaxError, ValueError) as exc:
        raise FetchError("this is not an RSS or Atom feed") from exc
    if root.getroottree().docinfo.doctype:
        raise FetchError("a feed with a DOCTYPE is not read")
    if _name(root) not in ("rss", "RDF", "feed"):
        raise FetchError("this is not an RSS or Atom feed")
    atom = _name(root) == "feed"
    entries: list[Entry] = []
    wrong: list[tuple[str, str]] = []
    name = "entry" if atom else "item"
    for number, item in enumerate(root.iter(f"{{*}}{name}", name)):
        try:
            entry = _atom(item, url) if atom else _rss(item, url)
        except HtmlRefused as exc:
            wrong.append((f"{name}[{number}]", str(exc)))
            continue
        if entry is not None:
            entries.append(entry)
    return entries, None, wrong


def _entry(id_: str, title: str, url: str | None, updated: str, text: str, whole: bool) -> Any:
    name = id_ or url or ""
    if not name or not (text or url):
        return None
    return Entry(name, " ".join(title.split())[:1000], url, text.strip(), updated, whole)


def _rss(item: etree._Element, base: str) -> Entry | None:
    guid = _child(item, "guid")
    link = _link(base, _text(_child(item, "link")))
    if link is None and guid is not None and guid.get("isPermaLink", "true") == "true":
        link = _link(base, _text(guid)) if _text(guid).startswith("http") else None
    whole = _child(item, "encoded")
    body = whole if whole is not None else _child(item, "description")
    return _entry(
        _text(guid) or item.get("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}about", ""),
        _text(_child(item, "title")),
        link,
        _text(_child(item, "pubDate", "date")),
        _converted(_text(body)),
        whole is not None,
    )


def _atom(item: etree._Element, base: str) -> Entry | None:
    links = [
        child.get("href")
        for child in item
        if _name(child) == "link" and child.get("rel", "alternate") == "alternate"
    ]
    content = _child(item, "content")
    if content is not None and content.get("src"):
        content = None
    body = content if content is not None else _child(item, "summary")
    title = _child(item, "title")
    return _entry(
        _text(_child(item, "id")),
        _markup(title) if title is not None else "",
        _link(base, links[0] if links else None),
        _text(_child(item, "updated", "published")),
        _markup(body) if body is not None else "",
        content is not None,
    )


def parse_json_feed(body: bytes, url: str) -> Parsed:
    """One page of a custom feed."""
    try:
        feed = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise FetchError("this is not a JSON feed") from exc
    items = feed.get("items") if isinstance(feed, dict) else None
    if not isinstance(items, list):
        raise FetchError("this is not a JSON feed: it has no list of 'items'")
    entries: list[Entry] = []
    wrong: list[tuple[str, str]] = []
    for number, item in enumerate(items):
        if not isinstance(item, dict):
            wrong.append((f"items[{number}]", "not an object"))
            continue
        fields = {
            name: storable(item[name]) if isinstance(item.get(name), str) else ""
            for name in ("id", "title", "url", "updated", "text", "markdown", "html")
        }
        if isinstance(item.get("id"), int):
            fields["id"] = str(item["id"])
        if not fields["id"]:
            wrong.append((f"items[{number}]", "no 'id'"))
            continue
        try:
            text = fields["markdown"] or _converted(fields["html"]) or fields["text"]
        except HtmlRefused as exc:
            wrong.append((f"items[{number}]", str(exc)))
            continue
        entry = _entry(
            fields["id"],
            fields["title"],
            _link(url, fields["url"]),
            fields["updated"],
            text,
            bool(text.strip()),
        )
        if entry is None:
            wrong.append((f"items[{number}]", "neither text nor a 'url'"))
            continue
        entries.append(entry)
    following = feed.get("next")
    if following is None or following == "":
        return entries, None, wrong
    link = _link(url, following) if isinstance(following, str) else None
    if link is None or urlsplit(link)[:2] != urlsplit(url)[:2]:
        raise FetchError("'next' must be an address on the feed's own host")
    return entries, link, wrong
