"""HTML turned into its readable text (#777)."""

from __future__ import annotations

import contextlib
import time

import pytest

from scf_knowledge.html_text import HtmlRefused, _check_attributes, html_to_markdown, read_html

PAGE = """
<html><head><title> Run  book </title><style>p { color: red }</style></head>
<body onload="steal()">
  <h1>Restart</h1>
  <script>steal()</script>
  <!-- secret comment -->
  <p style="display:none">hidden one</p><p hidden>hidden two</p>
  <p aria-hidden="true">hidden three</p>
  <p onclick="steal()">Press the <a href="https://example.com/b">button</a>
     or <a href="javascript:steal()">this</a>.</p>
  <img src="https://tracker.example/pixel.png">
  <iframe src="https://tracker.example/">frame</iframe>
  <ul><li>one</li><li>two</li></ul>
  <table><tr><th>Name</th><th>Port</th></tr><tr><td>api</td><td>80</td></tr></table>
  <pre>a = 1
  b = 2</pre>
</body></html>
"""


def test_a_page_keeps_what_a_reader_sees_and_nothing_that_runs() -> None:
    text = html_to_markdown(PAGE)
    assert read_html(PAGE).title == "Run book"
    assert "# Restart" in text
    assert "Press the [button](https://example.com/b) or this." in text
    for kept in ("one", "two", "Name", "api", "80", "a = 1\n  b = 2"):
        assert kept in text
    for gone in ("steal", "secret", "hidden", "tracker", "color", "frame"):
        assert gone not in text


def test_bytes_are_read_in_the_charset_the_page_names() -> None:
    page = '<meta charset="iso-8859-1"><p>Zo\xeb</p>'.encode("latin-1")
    assert html_to_markdown(page) == "Zo\xeb"


def test_what_is_not_a_page_gives_no_text() -> None:
    assert html_to_markdown("") == ""
    assert html_to_markdown(b"") == ""
    assert read_html("just words").title is None
    assert "just words" in html_to_markdown("just words")


WIDE = "<table><tr>" + "<td>a" * 9_000 + "<tr><td>b" * 14_000 + "</table>"
UNEVEN = ("<table><tr>" + "<td>a" * 90 + "<tr><td>b" * 500 + "</table>") * 20
LISTS = "<ul><li>" * 80 + "x<br>" * 20_000
QUOTES = "<blockquote>" * 80 + "x<br>" * 20_000


#: Rows inside cells inside rows, without a table of their own.
NESTED = "<table>" + "<tr><td>a<td><div>" * 80 + "w<br>" * 200_000


@pytest.mark.parametrize(
    "page", [WIDE, UNEVEN, LISTS, QUOTES, NESTED], ids=["wide", "uneven", "li", "q", "nested"]
)
def test_a_small_page_does_not_become_a_huge_text(page: str) -> None:
    text = html_to_markdown(page)
    assert len(text) < 6 * len(page)
    if page is NESTED:
        assert (text.count("a"), text.count("w")) == (80, 200_000)
    elif "<td>" in page:  # and none of its cells is lost
        assert (text.count("a"), text.count("b")) == (page.count("<td>a"), page.count("<td>b"))


def test_an_uneven_table_is_still_a_table() -> None:
    page = "<table><tr><th>Name<th>Port<tr><td>api<td>80<tr><td>db</table>"
    assert html_to_markdown(page) == "| Name | Port |\n| --- | --- |\n| api | 80 |\n| db |  |"


@pytest.mark.parametrize("rest", ["\t" * 1_000_000, "/" * 1_000_000, 'b="' + " x" * 500_000])
def test_the_attributes_of_tags_inside_tags_are_counted_once(rest: str) -> None:
    started = time.perf_counter()
    with contextlib.suppress(HtmlRefused):
        _check_attributes("<a " * 1_400 + rest)
    assert time.perf_counter() - started < 2  # it took ten seconds and more


@pytest.mark.parametrize(
    "page",
    [
        "<p " + "a b c d " * 50_000 + ">x",
        "<p " + "a=\">\" b='>' " * 20_000 + ">x",
        "<script>1</script x><p " + "a " * 200_000 + ">x",
        '<!--<p a="--><p ' + "a " * 200_000 + '>x"',
        "<p a " * 200_000 + ">x",
        ("<p a " * 1_000 + ">") * 200,
        ("<p " + "a " * 200_000 + ">x").encode("utf-16"),
    ],
    ids=["many", "quoted", "after-a-script", "after-a-comment", "in-each-other", "all", "utf-16"],
)
def test_a_tag_with_too_many_attributes_is_refused_before_it_is_parsed(page: str | bytes) -> None:
    started = time.monotonic()
    with pytest.raises(HtmlRefused, match="attributes"):
        html_to_markdown(page)
    assert time.monotonic() - started < 2


def test_what_looks_like_a_tag_in_a_script_is_not_one() -> None:
    page = '<script data-x="a>b">if (a<b) { ' + "x = 1; " * 5_000 + "}</script><p>text</p>"
    assert html_to_markdown(page) == "text"


def test_a_page_that_the_parser_would_cut_short_is_refused() -> None:
    assert html_to_markdown("<div>" * 200 + "deep") == "deep"
    with pytest.raises(HtmlRefused, match="nested too deeply"):
        html_to_markdown("<p>top</p>" + "<div>" * 300 + "deep")


def test_a_row_or_cell_inside_a_form_is_part_of_the_table() -> None:
    page = "<table><tr><td>a<td>b</tr><form><tr><td>c<td>d</tr></form></table>"
    assert html_to_markdown(page) == "| a | b |\n| --- | --- |\n| c | d |"
