"""HTML turned into its readable text (#777)."""

from __future__ import annotations

import pytest

from scf_knowledge.html_text import html_title, html_to_markdown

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
    assert html_title(PAGE) == "Run book"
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
    assert html_title("just words") is None
    assert "just words" in html_to_markdown("just words")
    html_to_markdown("<div>" * 50_000 + "deep")  # does not raise


WIDE = "<table><tr>" + "<td>a" * 9_000 + "<tr><td>b" * 14_000 + "</table>"
UNEVEN = ("<table><tr>" + "<td>a" * 90 + "<tr><td>b" * 500 + "</table>") * 20
LISTS = "<ul><li>" * 80 + "x<br>" * 20_000
QUOTES = "<blockquote>" * 80 + "x<br>" * 20_000


@pytest.mark.parametrize("page", [WIDE, UNEVEN, LISTS, QUOTES], ids=["wide", "uneven", "li", "q"])
def test_a_small_page_does_not_become_a_huge_text(page: str) -> None:
    text = html_to_markdown(page)
    assert len(text) < 6 * len(page)
    if "<td>" in page:  # and none of its cells is lost
        assert (text.count("a"), text.count("b")) == (page.count("<td>a"), page.count("<td>b"))


def test_an_uneven_table_is_still_a_table() -> None:
    page = "<table><tr><th>Name<th>Port<tr><td>api<td>80<tr><td>db</table>"
    assert html_to_markdown(page) == "| Name | Port |\n| --- | --- |\n| api | 80 |\n| db |  |"
