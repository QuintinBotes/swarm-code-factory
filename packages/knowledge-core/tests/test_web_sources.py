"""Fetching web pages and feeds, and what is read from them (#778)."""

from __future__ import annotations

import gzip
import json
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from mcp_fakes import FakeChunkStore, FakeLedger, FakeRunRecorder

from scf_knowledge import mcp_indexer, web_sources
from scf_knowledge.fetch import FetchError, Robots, WebClient
from scf_knowledge.mcp_chunking import McpResourceChunker
from scf_knowledge.mcp_indexer import McpSyncIndexer, SyncDirection, SyncReport, server_token
from scf_knowledge.web_sources import (
    MAX_ENTRY_PAGES,
    MAX_PAGE_BYTES,
    FeedFetcher,
    PageFetcher,
    parse_feed,
    parse_json_feed,
)

SOURCE, WORKSPACE = uuid.uuid4(), uuid.uuid4()

Answer = tuple[int, dict[str, str], bytes]


class Site:
    """A web server on this machine: what each path answers, and what it was asked."""

    def __init__(self) -> None:
        self.answers: dict[str, Answer | Callable[[BaseHTTPRequestHandler], None]] = {}
        self.asked: list[tuple[str, dict[str, str]]] = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                headers = {name.lower(): value for name, value in self.headers.items()}
                site.asked.append((self.path, headers))
                answer = site.answers.get(self.path, (404, {}, b"no"))
                if callable(answer):
                    answer(self)
                    return
                status, extra, body = answer
                etag = extra.get("ETag")
                if etag and headers.get("if-none-match") == etag:
                    status, body = 304, b""
                self.send_response(status)
                for name, value in {"Content-Length": str(len(body)), **extra}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def page(self, path: str, html: str, **headers: str) -> None:
        self.answers[path] = (200, {"Content-Type": "text/html", **headers}, html.encode())

    def paths(self) -> list[str]:
        return [path for path, _ in self.asked if path != "/robots.txt"]


@pytest.fixture
def site() -> Iterator[Site]:
    Robots._kept.clear()
    site = Site()
    yield site
    site.server.shutdown()
    site.server.server_close()


@pytest.fixture
def client() -> Iterator[WebClient]:
    # Without the guard, which the worker's tests use: these are about everything else.
    client = WebClient(lambda inner: inner, any_port=["127.0.0.1"], total_seconds=3)
    yield client
    client.close()


# --- the client ---------------------------------------------------------------- #


def test_redirects_are_followed_a_few_times_and_checked_each_time(site, client) -> None:
    for n in range(7):
        site.answers[f"/{n}"] = (302, {"Location": f"/{n + 1}"}, b"")
    site.page("/7", "end")
    checked: list[str] = []
    assert client.get(f"{site.url}/2", max_bytes=99, check=checked.append).body == b"end"
    assert [url.rsplit("/", 1)[1] for url in checked] == ["2", "3", "4", "5", "6", "7"]
    with pytest.raises(FetchError, match="redirects more than 5 times"):
        client.get(f"{site.url}/1", max_bytes=99)


def test_a_key_is_not_sent_on_to_another_host(site, client) -> None:
    other = Site()
    other.page("/", "hello")
    site.answers["/"] = (302, {"Location": f"{other.url}/"}, b"")
    client.get(f"{site.url}/", max_bytes=99, headers={"authorization": "Bearer key"})
    other.server.shutdown()
    other.server.server_close()
    assert site.asked[0][1]["authorization"] == "Bearer key"
    assert "authorization" not in other.asked[0][1]
    assert other.asked[0][1]["user-agent"] == "scf-knowledge"


def test_an_answer_stops_at_its_limit_also_when_it_expands(site, client) -> None:
    site.page("/fits", "x" * 1_000)
    site.page("/big", "x" * 1_001)
    bomb = gzip.compress(b"\0" * 50_000_000)
    site.answers["/bomb"] = (200, {"Content-Encoding": "gzip"}, bomb)
    site.answers["/other"] = (200, {"Content-Encoding": "br"}, b"x")

    def endless(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.end_headers()
        try:
            while True:
                handler.wfile.write(b"x" * 1_000)
        except OSError:
            pass

    site.answers["/endless"] = endless
    assert len(client.get(f"{site.url}/fits", max_bytes=1_000).body) == 1_000
    for path in ("/big", "/bomb", "/endless"):
        with pytest.raises(FetchError, match="larger than 1,000 bytes"):
            client.get(f"{site.url}{path}", max_bytes=1_000)
    with pytest.raises(FetchError, match="packed as 'br'"):
        client.get(f"{site.url}/other", max_bytes=1_000)


@pytest.mark.parametrize("part", ["headers", "body"])
def test_a_server_that_trickles_is_stopped_in_time(site, part) -> None:
    def slow(handler: BaseHTTPRequestHandler) -> None:
        handler.wfile.write(b"HTTP/1.1 200 OK\r\n" + (b"\r\n" if part == "body" else b"X-A: "))
        try:
            for _ in range(100):  # each byte comes well within any limit on one read
                handler.wfile.write(b"a")
                handler.wfile.flush()
                time.sleep(0.1)
        except OSError:
            pass

    site.answers["/"] = slow
    client = WebClient(lambda inner: inner, any_port=["127.0.0.1"], total_seconds=0.6)
    started = time.monotonic()
    with pytest.raises(FetchError, match="did not answer in time"):
        client.get(f"{site.url}/", max_bytes=9_999)
    assert time.monotonic() - started < 5
    client.close()


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("ftp://example.com/", "only http"),
        ("file:///etc/passwd", "only http"),
        ("https://example.com:22/", "port 22"),
        ("https://user@example.com/", "password"),
        ("https://[bad/", "not a web address"),
    ],
)
def test_other_addresses_are_refused_before_anything_is_sent(client, url, reason) -> None:
    with pytest.raises(FetchError, match=reason):
        client.get(url, max_bytes=9)


# --- robots.txt ------------------------------------------------------------------ #


def test_robots_txt_is_followed_and_asked_for_once_a_day(site, client) -> None:
    site.answers["/robots.txt"] = (
        200,
        {},
        b"User-agent: *\nDisallow: /\n\nUser-agent: scf-knowledge\nDisallow: /private\n",
    )
    now = [0.0]
    robots = Robots(client, clock=lambda: now[0])
    robots.check(f"{site.url}/open")
    with pytest.raises(FetchError, match=r"robots.txt of 127.0.0.1 does not allow it"):
        robots.check(f"{site.url}/private/a")
    assert len(site.asked) == 1
    now[0] = 86_401
    robots.check(f"{site.url}/open")
    assert len(site.asked) == 2


def test_no_robots_txt_allows_everything_and_a_broken_one_nothing_yet(site, client) -> None:
    Robots(client).check(f"{site.url}/a")
    Robots._kept.clear()
    site.answers["/robots.txt"] = (503, {}, b"")
    with pytest.raises(FetchError, match="not now"):
        Robots(client).check(f"{site.url}/a")
    site.answers["/robots.txt"] = (200, {}, b"")
    Robots(client).check(f"{site.url}/a")  # what failed is not kept


# --- syncing ----------------------------------------------------------------------- #


class Index:
    """One source's index, synced again and again."""

    def __init__(self, client: WebClient, url: str, kind: str) -> None:
        self.client, self.url, self.kind = client, url, kind
        self.store, self.ledger = FakeChunkStore(), FakeLedger()
        self.state: str | None = None

    def sync(self) -> SyncReport:
        def known(uri: str) -> str | None:
            row = self.ledger.get(SOURCE, uri)
            return server_token(row.change_token) if row else None

        robots = Robots(self.client)
        fetcher = (
            PageFetcher(self.client, robots, self.url, known, state=self.state)
            if self.kind == "page"
            else FeedFetcher(
                self.client,
                robots,
                self.url,
                known,
                custom=self.kind == "json_feed",
                state=self.state,
            )
        )
        report = McpSyncIndexer(
            fetcher=fetcher,
            chunker=McpResourceChunker(),
            indexer=self.store,
            ledger=self.ledger,
            runs=FakeRunRecorder(),
        ).sync(
            source_id=SOURCE,
            workspace_id=WORKSPACE,
            connection_slug="",
            allowed_namespaces=None,
            mode=SyncDirection.incremental,
        )
        if report.error is None:
            self.state = fetcher.state
        return report

    def text(self) -> dict[str, str]:
        return {
            path: "\n".join(chunk.content for chunk in chunks)
            for path, chunks in self.store.by_path.items()
            if chunks
        }


def test_a_page_is_one_document_with_its_link_and_is_not_read_again_unchanged(site, client) -> None:
    site.page("/a", "<title>Guide</title><h1>Setup</h1><p>Use port 80.</p>", ETag='"1"')
    index = Index(client, f"{site.url}/a", "page")
    first = index.sync()
    assert (first.error, first.resources_indexed) == (None, 1)
    [chunks] = index.store.by_path.values()
    assert "Use port 80." in chunks[-1].content
    assert (chunks[0].path, chunks[0].metadata["url"]) == (index.url, index.url)
    assert chunks[0].metadata["title"] == "Guide"

    assert index.sync().resources_skipped == 1
    assert site.asked[-1][1]["if-none-match"] == '"1"'

    # Another ETag and the same text: the text decides.
    site.page("/a", "<title>Guide</title><h1>Setup</h1><p>Use port 80.</p>", ETag='"2"')
    index.store.reset_calls()
    assert index.sync().resources_skipped == 1
    assert index.store.index_calls == []
    index.sync()
    assert site.asked[-1][1]["if-none-match"] == '"2"'

    site.page("/a", "<h1>Setup</h1><p>Use port 81.</p>", ETag='"3"')
    assert index.sync().resources_indexed == 1
    assert "81" in index.text()[index.url]
    assert "80." not in index.text()[index.url]


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ((503, {}, b""), "The server said 503"),
        ((404, {}, b""), "The server said 404"),
        ((200, {"Content-Type": "image/png"}, b"\x89PNG"), "it is not a page of text"),
        ((200, {"Content-Type": "text/html"}, b"<div id=app></div>"), "no text of its own"),
        ((200, {"Content-Type": "text/html"}, b"<div>" * 300 + b"x"), "nested too deeply"),
        (
            (200, {"Content-Type": "text/html"}, b"<ul><li>" * 100 + b"x<br>" * 180_000),
            "its text is larger than 1,000,000 bytes",
        ),
    ],
)
def test_a_page_that_fails_keeps_what_was_read(site, client, answer, reason) -> None:
    site.page("/a", "<p>Kept.</p>")
    index = Index(client, f"{site.url}/a", "page")
    index.sync()
    site.answers["/a"] = answer
    report = index.sync()
    assert reason in (report.error or "")
    assert "Kept." in index.text()[index.url]


def test_a_page_that_begins_to_redirect_to_another_site_keeps_what_was_read(site, client) -> None:
    # Two names of this machine, so two sites.
    elsewhere = site.url.replace("127.0.0.1", "localhost")
    client = WebClient(lambda inner: inner, any_port=["127.0.0.1", "localhost"], total_seconds=3)
    site.page("/a", "<p>Kept.</p>")
    site.page("/login", "<p>Sign in.</p>")
    index = Index(client, f"{site.url}/a", "page")
    index.sync()
    site.answers["/a"] = (302, {"Location": f"{elsewhere}/login"}, b"")
    assert "it leads to localhost now" in (index.sync().error or "")
    assert index.text()[index.url].endswith("Kept.")

    # One that always was elsewhere is read there, each time.
    site.answers["/b"] = (302, {"Location": f"{elsewhere}/login"}, b"")
    moved = Index(client, f"{site.url}/b", "page")
    assert (moved.sync().error, moved.sync().error) == (None, None)
    client.close()


def _rss(*items: str) -> bytes:
    return (
        '<?xml version="1.0"?><rss version="2.0" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>'
        f"<title>News</title>{''.join(items)}</channel></rss>"
    ).encode()


def _item(number: int, *, whole: bool = True, base: str = "https://example.com") -> str:
    body = f"&lt;p&gt;Text of {number}&lt;/p&gt;"
    tag = "content:encoded" if whole else "description"
    return (
        f"<item><title>Entry {number}</title><link>{base}/{number}</link>"
        f'<guid isPermaLink="false">id-{number}</guid><{tag}>{body}</{tag}></item>'
    )


def test_an_entry_that_fell_off_the_feed_stays_and_a_changed_one_is_read_again(
    site, client, monkeypatch
) -> None:
    site.answers["/feed"] = (200, {"ETag": '"1"'}, _rss(_item(1), _item(2)))
    index = Index(client, f"{site.url}/feed", "feed")
    assert index.sync().resources_indexed == 2
    assert set(index.text()) == {"id-1", "id-2"}
    assert "# Entry 1" in index.text()["id-1"]
    assert index.store.by_path["id-1"][0].metadata["url"] == "https://example.com/1"

    unchanged = index.sync()
    assert (unchanged.resources_seen, unchanged.error) == (0, None)  # a 304 for the whole feed

    monkeypatch.setattr(mcp_indexer, "CHUNKER_VERSION", 0)  # another one read it
    assert index.sync().resources_indexed == 2
    monkeypatch.undo()

    changed = _item(2).replace("Text of 2", "New text of 2")
    site.answers["/feed"] = (200, {"ETag": '"2"'}, _rss(changed, _item(3)))
    report = index.sync()
    assert (report.resources_indexed, report.resources_deleted) == (2, 0)
    assert set(index.text()) == {"id-1", "id-2", "id-3"}
    assert "New text of 2" in index.text()["id-2"]


def test_an_entry_with_only_a_summary_has_its_page_read_within_the_rules(site, client) -> None:
    site.answers["/robots.txt"] = (200, {}, b"User-agent: *\nDisallow: /2\n")
    site.page("/1", "<p>The whole story.</p>")
    site.page("/2", "<p>Not for robots.</p>")
    items = [_item(n, whole=False, base=site.url) for n in (1, 2)]
    site.answers["/feed"] = (200, {}, _rss(*items))
    index = Index(client, f"{site.url}/feed", "feed")
    report = index.sync()
    assert report.error is None
    assert "The whole story." in index.text()["id-1"]
    assert "Text of 2" in index.text()["id-2"]
    assert "/2" not in site.paths()
    [sample] = report.files_skipped_sample
    assert sample == f"{site.url}/2 (robots.txt of 127.0.0.1 does not allow it)"
    asked = len(site.paths())
    index.sync()
    assert site.paths()[asked:] == ["/feed"]  # what it has is not read again


def test_an_entry_whose_page_cannot_be_read_now_keeps_the_text_it_had(site, client) -> None:
    site.page("/1", "<p>The whole story.</p>")
    site.answers["/feed"] = (200, {}, _rss(_item(1, whole=False, base=site.url)))
    index = Index(client, f"{site.url}/feed", "feed")
    index.sync()
    changed = _item(1, whole=False, base=site.url).replace("Text of 1", "Corrected")
    site.answers["/feed"] = (200, {}, _rss(changed))
    site.answers["/1"] = (503, {}, b"")
    for _ in range(2):  # and it is asked for each time
        asked = len(site.paths())
        report = index.sync()
        assert (report.resources_skipped, report.files_skipped) == (1, {"The server said 503": 1})
        assert site.paths()[asked:] == ["/feed", "/1"]
        assert "The whole story." in index.text()["id-1"]
    site.page("/1", "<p>The corrected story.</p>")
    assert index.sync().resources_indexed == 1
    assert "The corrected story." in index.text()["id-1"]


def test_a_summary_stands_in_only_until_the_page_can_be_read(site, client) -> None:
    site.answers["/feed"] = (200, {}, _rss(_item(1, whole=False, base=site.url)))
    site.answers["/1"] = (503, {}, b"")
    index = Index(client, f"{site.url}/feed", "feed")
    index.sync()
    assert "Text of 1" in index.text()["id-1"]
    changed = _item(1, whole=False, base=site.url).replace("Text of 1", "New summary")
    site.answers["/feed"] = (200, {}, _rss(changed))
    index.sync()
    assert "New summary" in index.text()["id-1"]
    site.page("/1", "<p>The whole story.</p>")
    index.sync()
    assert "The whole story." in index.text()["id-1"]


def test_what_is_too_large_is_left_out_and_a_feed_ends_somewhere(site, client, monkeypatch) -> None:
    items = [{"id": "big", "text": "x" * (MAX_PAGE_BYTES + 1)}, {"id": "small", "text": "Fits."}]
    site.answers["/feed"] = (200, {}, json.dumps({"items": items, "next": "/2"}).encode())
    site.answers["/2"] = (200, {}, json.dumps({"items": [{"id": "next", "text": "y"}]}).encode())
    index = Index(client, f"{site.url}/feed", "json_feed")
    report = index.sync()
    assert (report.error, report.files_skipped) == (None, {"too_large": 1})
    assert set(index.text()) == {"small", "next"}

    monkeypatch.setattr(web_sources, "MAX_ALL_FEED_BYTES", MAX_PAGE_BYTES + 100)
    report = Index(client, f"{site.url}/feed", "json_feed").sync()
    assert report.error == f"the feed has more than {MAX_PAGE_BYTES + 100:,} bytes"


def test_text_that_cannot_be_stored_is_made_storable(site, client) -> None:
    body = b'{"items": [{"id": "a\\ud800", "title": "T\\udc00", "text": "half \\ud83d\\u0000."}]}'
    site.answers["/feed"] = (200, {}, body)
    index = Index(client, f"{site.url}/feed", "json_feed")
    assert index.sync().error is None
    assert "half ?." in index.text()["a?"]
    assert index.store.by_path["a?"][0].metadata["title"] == "T?"


def test_a_304_that_was_not_asked_for_is_an_error_and_no_empty_page(site, client) -> None:
    site.answers["/a"] = (304, {}, b"")
    report = Index(client, f"{site.url}/a", "page").sync()
    assert report.error == "The server said 304, which was not asked for"


def test_one_sync_reads_so_many_pages_and_the_next_goes_on(site, client) -> None:
    count = MAX_ENTRY_PAGES + 5
    for n in range(count):
        site.page(f"/{n}", f"<p>Story {n}</p>")
    items = [_item(n, whole=False, base=site.url) for n in range(count)]
    site.answers["/feed"] = (200, {"ETag": '"1"'}, _rss(*items))
    index = Index(client, f"{site.url}/feed", "feed")
    first = index.sync()
    assert (first.resources_indexed, first.files_skipped) == (50, {"too_many_pages": 5})
    assert index.sync().resources_indexed == 5
    assert len(index.text()) == count


def test_a_custom_feed_is_followed_to_its_last_page(site, client) -> None:
    def feed(**body: object) -> Answer:
        return 200, {"Content-Type": "application/json"}, json.dumps(body).encode()

    site.answers["/f"] = feed(
        items=[{"id": 1, "title": "One", "url": "/one", "markdown": "# Hi\n\nFirst."}],
        next="/f?p=2",
    )
    site.answers["/f?p=2"] = feed(items=[{"id": "2", "title": "Two", "html": "<p>Second.</p>"}])
    index = Index(client, f"{site.url}/f", "json_feed")
    assert index.sync().error is None
    assert "First." in index.text()["1"]
    assert "Second." in index.text()["2"]
    assert index.store.by_path["1"][0].metadata["url"] == f"{site.url}/one"

    site.answers["/f?p=2"] = feed(items=[], next="/f?p=2")
    assert "more than 200 pages" in (index.sync().error or "")
    assert len(index.text()) == 2


# --- reading a feed ------------------------------------------------------------------ #


def test_atom_and_rss_1_are_read() -> None:
    atom = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
      <id>tag:x,1</id><title type="html">A &amp;lt;b&amp;gt;</title><updated>2026-01-01</updated>
      <link rel="self" href="/no"/><link href="/yes"/>
      <content type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml"><p>Body</p></div></content>
      </entry><entry><id>2</id><title>B</title><summary>Short</summary></entry></feed>"""
    [first, second], _, _ = parse_feed(atom, "https://example.com/feed")
    assert (first.id, first.url, first.text, first.whole) == (
        "tag:x,1",
        "https://example.com/yes",
        "Body",
        True,
    )
    assert (second.text, second.whole, second.url) == ("Short", False, None)

    rdf = b"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
      xmlns="http://purl.org/rss/1.0/"><item rdf:about="https://e.com/1"><title>T</title>
      <link>https://e.com/1</link><description>D</description></item></rdf:RDF>"""
    [entry], _, _ = parse_feed(rdf, "https://e.com/")
    assert (entry.id, entry.url, entry.text) == ("https://e.com/1", "https://e.com/1", "D")


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"<html></html>",
        b"<rss><channel><item>",
        b'<!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]><rss><channel><item>'
        b"<guid>1</guid><description>&x;</description></item></channel></rss>",
    ],
)
def test_what_is_no_feed_or_names_entities_is_refused(body) -> None:
    with pytest.raises(FetchError):
        parse_feed(body, "https://example.com/")


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (b"[]", "no list of 'items'"),
        (b"nope", "not a JSON feed"),
        (b'{"items": [], "next": "https://other.example/2"}', "own host"),
        (b'{"items": [], "next": 7}', "own host"),
    ],
)
def test_a_custom_feed_that_is_wrong_says_how(body, reason) -> None:
    with pytest.raises(FetchError, match=reason):
        parse_json_feed(body, "https://example.com/feed")


def test_an_item_that_is_wrong_is_left_out_and_named_and_stops_no_other(site, client) -> None:
    items = ["a", {"text": "a"}, {"id": "a"}, {"id": "good", "text": "Fits."}]
    site.answers["/feed"] = (200, {}, json.dumps({"items": items}).encode())
    index = Index(client, f"{site.url}/feed", "json_feed")
    report = index.sync()
    assert report.error is None
    assert set(index.text()) == {"good"}
    assert report.files_skipped_sample == [
        "items[0] (not an object)",
        "items[1] (no 'id')",
        "items[2] (neither text nor a 'url')",
    ]


def test_an_entry_whose_html_is_too_much_is_left_out_before_it_is_converted(site, client) -> None:
    large, wide = "<p>" + "x" * MAX_PAGE_BYTES, "<p " + "a " * 200_000 + ">x"
    items = [{"id": "l", "html": large}, {"id": "w", "html": wide}, {"id": "ok", "html": "<p>ok"}]
    site.answers["/json"] = (200, {}, json.dumps({"items": items}).encode())
    escaped = [
        f"<item><guid isPermaLink='false'>{item['id']}</guid>"
        f"<description>{escape(item['html'])}</description></item>"
        for item in items
    ]
    site.answers["/rss"] = (200, {}, _rss(*escaped))
    for path, kind in (("/json", "json_feed"), ("/rss", "feed")):
        index = Index(client, f"{site.url}{path}", kind)
        report = index.sync()
        assert (report.error, list(index.text())) == (None, ["ok"])
        assert report.files_skipped == {"too_large": 1, "a tag has more than 3,000 attributes": 1}


def test_links_that_run_something_are_no_links() -> None:
    [entry], _, _ = parse_json_feed(
        b'{"items": [{"id": "1", "url": "javascript:alert(1)", "text": "a"}]}', "https://e.com/"
    )
    assert entry.url is None
