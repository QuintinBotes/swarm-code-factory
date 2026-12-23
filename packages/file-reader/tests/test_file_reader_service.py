"""The reader as a service, and the client that asks it."""

from __future__ import annotations

import contextlib
import io
import logging
import socketserver
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import replace

import httpx
import pytest
from docx import Document

from scf_reader import client, server
from scf_reader.client import (
    FileRefusedError,
    ReaderLostError,
    ReaderUnavailableError,
    ask_reader,
    readable,
)
from scf_reader.kinds import KINDS, MAX_TEXT_CHARS, OUTPUT_BYTES, Kind


@pytest.fixture
def url() -> Iterator[str]:
    running = server.serve("127.0.0.1", 0)
    threading.Thread(target=running.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{running.server_address[1]}"
    running.shutdown()
    running.server_close()


def word(text: str) -> bytes:
    document = Document()
    document.add_paragraph(text)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def test_a_file_goes_out_and_its_text_comes_back(url: str) -> None:
    assert ask_reader("Größe & plan.DOCX", word("Hello é"), url=url)["text"] == "Hello é"
    assert httpx.get(f"{url}/health").status_code == 200


@pytest.mark.parametrize(
    ("name", "data", "reason"),
    [
        ("a.exe", b"MZ", "can't be read"),
        ("a.docm", b"PK\x03\x04", "macros"),
        ("a.pdf", b"PK\x03\x04", "not what its ending"),
        ("a.pdf", b"%PDF-1.7 and then nothing of use", "broken"),
        ("a.docx", b"PK\x03\x04 broken", "broken"),
    ],
)
def test_a_file_it_will_not_read_has_a_reason(
    url: str, name: str, data: bytes, reason: str
) -> None:
    with pytest.raises(FileRefusedError, match=reason):
        ask_reader(name, data, url=url)


_NAMES = """<!DOCTYPE rdf:RDF [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;">]>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">&b;</rdf:RDF>"""


def test_a_vocabulary_comes_back_as_kinds_and_relations(url: str) -> None:
    owl = "http://www.w3.org/2002/07/owl#"
    found = ask_reader("a.ttl", f"<urn:x:Team> a <{owl}Class> .".encode(), url=url)
    assert [kind["address"] for kind in found["kinds"]] == ["urn:x:Team"]
    for name, data, reason in (
        ("a.ttl", "<urn:x:a> a\n<urn:x:b> ] .", "line 2"),
        ("a.ttl", "a\0b", "not what its ending"),
        ("a.rdf", _NAMES, "entities"),
        ("a.jsonld", '{"@context": "https://a.test/c"}', "a.test"),
        ("a.jsonld", "<rdf/>", "not what its ending"),
    ):
        with pytest.raises(FileRefusedError, match=reason):
            ask_reader(name, data.encode(), url=url)


def test_one_that_hangs_or_dies_is_stopped_and_the_next_is_read(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def starts(_: bytes) -> bool:
        return True

    # ``time:sleep`` gets bytes and fails at once; ``os:abort`` takes the process with it.
    monkeypatch.setitem(KINDS, ".bad", Kind("time:sleep", starts))
    monkeypatch.setitem(KINDS, ".dead", Kind("faulthandler:_sigabrt", starts))
    monkeypatch.setitem(KINDS, ".slow", Kind("test.support:busy_retry", starts, seconds=0))
    for name, reason in (("a.bad", "broken"), ("a.dead", "could not be read"), ("a.slow", "took")):
        with pytest.raises(FileRefusedError, match=reason):
            ask_reader(name, b"x", url=url)
    assert ask_reader("a.docx", word("Still here"), url=url)["text"] == "Still here"


def test_too_large_a_file_is_refused_before_it_is_read(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "MAX_BODY_BYTES", 10)
    with pytest.raises(FileRefusedError, match="larger than"):
        ask_reader("a.pdf", b"%PDF-" + b"0" * 10, url=url)


def test_a_reader_that_is_not_there_says_nothing_of_the_file(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SCF_FILE_READER_URL", raising=False)
    with pytest.raises(ReaderUnavailableError, match="not set up"):
        ask_reader("a.pdf", b"%PDF-")
    with pytest.raises(ReaderUnavailableError, match="did not answer"):
        ask_reader("a.pdf", b"%PDF-", url="http://127.0.0.1:1")
    monkeypatch.setattr(server, "WAIT_SECONDS", 0.01)
    monkeypatch.setattr(server._Handler, "turns", threading.BoundedSemaphore(1))
    server._Handler.turns.acquire()
    # Large, so that the answer comes while the file is still being sent.
    with pytest.raises(ReaderUnavailableError, match="busy"):
        ask_reader("a.pdf", b"%PDF-" + b"0" * 20_000_000, url=url)


def test_which_files_are_for_the_reader() -> None:
    assert [name for name in ("a.PDF", "b.docx", "c.md", "d", "e.ttl") if readable(name)] == [
        "a.PDF",
        "b.docx",
    ]


def limited(code: str) -> str:
    """What ``code`` prints in a process with the limits of the one that reads a file."""
    start = "import os, sys, types; from scf_reader import child, kinds; child._limits(5, 10**9);"
    run = subprocess.run(  # nosec B603  # our own code
        [sys.executable, "-c", f"{start} {code}"], capture_output=True, text=True, timeout=60
    )
    return run.stdout


def test_too_much_text_is_refused_not_cut() -> None:
    long = "types.SimpleNamespace(read=lambda _: {'text': 'x' * (kinds.MAX_TEXT_CHARS + 1)})"
    said = limited(f"sys.modules['long'] = {long}; print(child._read('long:read', b''))")
    assert "more than 2,000,000 characters" in said


@pytest.mark.skipif(sys.platform != "linux", reason="macOS does not set these limits")
def test_one_that_needs_too_much_memory_is_refused() -> None:
    big = "types.SimpleNamespace(read=lambda _: bytearray(2 * 10**9))"
    said = limited(f"sys.modules['big'] = {big}; print(child._read('big:read', b''))")
    assert "too much memory" in said


def test_what_a_parser_prints_is_dropped_and_only_the_kind_of_error_is_logged(
    url: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    streams: list[object] = []
    start = subprocess.Popen

    def noted(*args: object, **options: object) -> object:
        streams.append(options["stderr"])
        return start(*args, **options)  # type: ignore[call-overload]

    monkeypatch.setattr(server.subprocess, "Popen", noted)
    with (
        caplog.at_level(logging.DEBUG, logger="scf_reader"),
        pytest.raises(FileRefusedError, match="broken"),
    ):
        ask_reader("a.docx", b"PK\x03\x04 the words of the file", url=url)
    assert streams == [subprocess.DEVNULL]
    assert "BadZipFile" in caplog.text
    assert "the words" not in caplog.text


def test_a_parser_logs_nothing() -> None:
    said = limited(
        "import io, logging; sys.argv = ['', 'x:y', '5', '1000000000'];"
        "sys.stdin = io.TextIOWrapper(io.BytesIO());"
        "child._read = lambda *_: {'logged': logging.getLogger('pdfminer').isEnabledFor(40)};"
        "child.main()"
    )
    assert said == '{"logged": false}'


def test_a_reader_that_stops_on_a_file_is_not_one_that_is_away(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stop(*_: object) -> None:
        raise SystemExit  # ends this connection without an answer

    monkeypatch.setattr(server, "read_apart", stop)
    with pytest.raises(ReaderLostError, match="stopped while"):
        ask_reader("a.pdf", b"%PDF-", url=url)
    with pytest.raises(ReaderUnavailableError) as away:
        ask_reader("a.pdf", b"%PDF-", url="http://127.0.0.1:1")
    assert not isinstance(away.value, ReaderLostError)


@contextlib.contextmanager
def answering(*parts: bytes, every: float = 0) -> Iterator[str]:
    """A reader that sends just ``parts``, whatever it is asked."""

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            while self.rfile.readline() != b"\r\n":
                pass
            self.rfile.read(5)  # the file
            with contextlib.suppress(OSError):  # who asked is gone
                for part in parts:
                    self.wfile.write(part)
                    time.sleep(every)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as running:
        running.daemon_threads = True
        threading.Thread(target=running.serve_forever, daemon=True).start()
        try:
            yield f"http://127.0.0.1:{running.server_address[1]}"
        finally:
            running.shutdown()


OK = b"HTTP/1.1 200 OK\r\n\r\n"


@pytest.mark.parametrize(
    "answer",
    [
        OK + b"no json",
        OK + b"[]",
        OK + b'{"result": 1}',
        OK + b'{"result": {"text": ["a"]}}',
        OK + b'{"result": {}}',
        b"HTTP/1.1 422 No\r\n\r\n[]",
        OK + b"[" * 1_000_000,
        b'HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\n\r\n{"result": {"text": "a"}}',
        OK + b'{"result": {"text": "a"}, "more": "' + b"a" * OUTPUT_BYTES + b'"}',
    ],
    ids=["text", "list", "number", "no-text", "nothing", "reason", "deep", "packed", "endless"],
)
def test_an_answer_of_another_shape_is_of_no_use(answer: bytes) -> None:
    with answering(answer) as url, pytest.raises(ReaderLostError, match="can be used"):
        ask_reader("a.pdf", b"%PDF-", url=url)


def test_who_asked_refuses_too_much_text_as_well() -> None:
    text = b"a" * (MAX_TEXT_CHARS + 1)
    with (
        answering(OK + b'{"result": {"text": "' + text + b'"}}') as url,
        pytest.raises(FileRefusedError, match="more than 2,000,000"),
    ):
        ask_reader("a.pdf", b"%PDF-", url=url)


@pytest.mark.parametrize("head", [b"", OK], ids=["head", "body"])
def test_an_answer_that_never_ends_is_not_waited_for(
    monkeypatch: pytest.MonkeyPatch, head: bytes
) -> None:
    monkeypatch.setattr(client, "MORE_SECONDS", 1)
    for ending in list(KINDS):
        monkeypatch.setitem(KINDS, ending, replace(KINDS[ending], seconds=0))
    began = time.monotonic()
    with (
        answering(head, *[b"x"] * 100, every=0.1) as url,
        pytest.raises(ReaderLostError, match="stopped while"),
    ):
        ask_reader("a.pdf", b"%PDF-", url=url)
    assert time.monotonic() - began < 3
