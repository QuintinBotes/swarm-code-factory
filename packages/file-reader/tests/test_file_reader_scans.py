"""Pictures and scanned pages (#785). Tesseract itself is stood in for, but for the last test."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
from typing import Any

import httpx
import pytest
from PIL import Image, ImageDraw, ImageFont

from scf_reader import pdf, scans
from scf_reader.child import _read
from scf_reader.client import FileRefusedError, FileWaitsError, ReaderLostError, ask_reader
from scf_reader.kinds import KINDS, Refused, is_picture

HEAD = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
)


def table(*words: tuple[int, int, float, str]) -> str:
    """What Tesseract says of ``(block, paragraph, sureness, word)``."""
    rows = [f"5\t1\t{b}\t{p}\t1\t1\t0\t0\t9\t9\t{sure}\t{word}" for b, p, sure, word in words]
    return "\n".join([HEAD, "1\t1\t0\t0\t0\t0\t0\t0\t99\t99\t-1\t", *rows])


def picture(kind: str = "PNG", size: tuple[int, int] = (400, 200), pages: int = 1) -> bytes:
    out = io.BytesIO()
    first, *more = [Image.new("L", size, 255) for _ in range(pages)]
    first.save(out, kind, **({"save_all": True, "append_images": more} if more else {}))
    return out.getvalue()


@pytest.fixture
def tesseract(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What each next picture says; an empty list is out of answers."""
    says: list[str] = []

    def run(command: list[str], **given: Any) -> subprocess.CompletedProcess[bytes]:
        assert command[0] == "tesseract"
        assert given["input"].startswith(b"P5")  # drawn again, never the file itself
        return subprocess.CompletedProcess(command, 0, says.pop(0).encode(), b"")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/tesseract")
    return says


def test_words_become_paragraphs_and_an_unsure_one_is_marked() -> None:
    said = table((1, 1, 96, "Acme"), (1, 1, 41.5, "0wes"), (1, 2, 90, "Paid."), (2, 1, 88, "世"))
    assert scans.paragraphs(said + "\n5\t1\t2\t1\t1\t2\t0\t0\t9\t9\t91\t界") == (
        "Acme 0wes[?]\n\nPaid.\n\n世界"
    )


def test_a_picture_is_read_and_a_tiff_has_pages(tesseract: list[str]) -> None:
    tesseract += [table((1, 1, 90, "Hello"))]
    assert scans.read(picture(), 1) == {"text": "Hello", "scanned": 1}
    tesseract += [table((1, 1, 90, "One")), table((1, 1, 90, "Two"))]
    found = scans.read(picture("TIFF", pages=2), 5)
    assert found["text"] == "<!-- page 1 -->\n\nOne\n\n<!-- page 2 -->\n\nTwo"
    assert found["scanned"] == 2


def test_a_picture_that_is_not_read_says_why(
    tesseract: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for data, left, reason in (
        (picture(), None, "switched that on"),
        (picture(size=(32, 32)), 9, "too small"),
        (picture()[:40], 9, "broken"),
        (picture(size=(9_000, 9_000)), 9, "million dots"),
    ):
        with pytest.raises(Refused, match=reason):
            scans.read(data, left)
    tesseract += [table()]
    assert _read("scf_reader.scans:read", picture(), 9) == {
        "reason": "there is no text in it",
        "scanned": 1,
    }
    many = _read("scf_reader.scans:read", picture("TIFF", pages=3), 2)
    assert many == {"reason": "the daily limit is reached", "later": True, "pages": 3}
    monkeypatch.setattr(scans, "MAX_SCANNED", 2)
    with pytest.raises(Refused, match="more than 2 scanned pages"):
        scans.read(picture("TIFF", pages=3), 9)
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with pytest.raises(Refused, match="not set up"):
        scans.read(picture(), 9)


def scanned_pdf(pages: int = 2) -> bytes:
    out = io.BytesIO()
    first, *more = [Image.new("L", (600, 800), 255) for _ in range(pages)]
    first.save(out, "PDF", save_all=True, append_images=more)
    return out.getvalue()


def test_only_the_scanned_pages_of_a_pdf_are_drawn_and_only_when_asked(
    tesseract: list[str],
) -> None:
    with pytest.raises(Refused, match="looks like a scan"):
        pdf.read(scanned_pdf(), None)
    tesseract += [table((1, 1, 90, "First")), table()]
    found = pdf.read(scanned_pdf(), 2)
    assert found["text"] == "<!-- page 1 -->\n\nFirst\n\n<!-- page 2 -->\n\n_No text on page 2._"
    assert found["scanned"] == 2
    with pytest.raises(Refused, match="daily limit"):
        pdf.read(scanned_pdf(), 1)


def test_the_ending_says_which_files_are_pictures() -> None:
    assert [end for end in KINDS if is_picture(f"A{end.upper()}")] == [
        ".png",
        ".jpg",
        ".jpeg",
        ".tif",
        ".tiff",
    ]


def test_the_client_tells_one_that_waits_from_one_that_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def answer(body: dict[str, Any]) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            assert request.url.params["scans"] == "3"
            return httpx.Response(422, stream=httpx.ByteStream(json.dumps(body).encode()))

        transport = httpx.MockTransport(respond)
        monkeypatch.setattr("scf_reader.client.TimedTransport", lambda _clock: transport)

    waits = {"reason": "the daily limit is reached", "later": True, "pages": 7}
    answer(waits)
    with pytest.raises(FileWaitsError) as later:
        ask_reader("a.png", b"", scans=3, url="http://reader")
    assert (later.value.pages, later.value.scanned) == (7, 0)
    empty = {"reason": "there is no text in it", "scanned": 1}
    answer(empty)
    with pytest.raises(FileRefusedError) as refused:
        ask_reader("a.png", b"", scans=3, url="http://reader")
    assert not isinstance(refused.value, FileWaitsError)
    assert refused.value.scanned == 1
    for wrong in ({**waits, "pages": "7"}, {**empty, "scanned": -5}):
        answer(wrong)
        with pytest.raises(ReaderLostError):
            ask_reader("a.png", b"", scans=3, url="http://reader")


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="needs Tesseract")
def test_tesseract_reads_a_page() -> None:
    page = Image.new("L", (1200, 400), 255)
    font = ImageFont.load_default(size=48)
    ImageDraw.Draw(page).text((60, 150), "The contract ends in March 2027.", 0, font)
    assert scans.words_in(page) == "The contract ends in March 2027."
