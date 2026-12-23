"""The file reader as a service: ``python -m scf_reader.server``.

``POST /read?name=<name>`` with the file as the body answers ``200 {"result": ...}``,
``422 {"reason": ...}`` for a file that won't be read, or ``503`` when it is busy. With
``&scans=<number>`` up to that many of its pages are read as pictures (#785).
``GET /health`` answers 200. It keeps nothing, and needs no key: only the API and the worker
can reach it.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from scf_reader.child import OUTPUT_BYTES
from scf_reader.kinds import KINDS, MAX_FILE_BYTES, Kind, Refused, kind_of, named

__all__ = ["PORT", "read_apart", "serve"]

PORT = 8090
#: Files read at once. Each may take a gigabyte of memory.
AT_ONCE = 2
#: How long a request waits for its turn.
WAIT_SECONDS = 30.0
MAX_BODY_BYTES = max(kind.max_bytes for kind in KINDS.values())

logger = logging.getLogger("scf_reader")


def read_apart(name: str, data: bytes, scans: int | None = None) -> dict[str, Any]:
    """Read one file in a process of its own; :class:`Refused` when it can't be."""
    kind = kind_of(name, data)
    with tempfile.TemporaryDirectory(prefix="scf-reader-") as room:
        return _run(kind, data, room, scans)


def _run(kind: Kind, data: bytes, room: str, scans: int | None) -> dict[str, Any]:
    seconds = kind.seconds_for(scans)
    numbers = [str(seconds), str(kind.memory_bytes)]
    more = [] if not kind.scans else ["" if scans is None else str(scans)]
    with (
        tempfile.TemporaryFile(dir=room) as given,
        tempfile.TemporaryFile(dir=room) as answer,
    ):
        given.write(data)
        given.seek(0)
        process = subprocess.Popen(  # nosec B603  # fixed argv, and no name from outside in it
            [sys.executable, "-I", "-m", "scf_reader.child", kind.handler, *numbers, *more],
            stdin=given,
            stdout=answer,
            # What a parser prints can hold the file's text, without end.
            stderr=subprocess.DEVNULL,
            cwd=room,
            # The reading may start no thread, and numpy's library ends the process when it can't.
            env={
                "HOME": room,
                "TMPDIR": room,
                "LANG": "C.UTF-8",
                "OPENBLAS_NUM_THREADS": "1",
                # Tesseract, which reads scans, is found here and takes one thread as well.
                "PATH": "/usr/bin:/bin",
                "OMP_THREAD_LIMIT": "1",
            },
            start_new_session=True,
        )
        try:
            process.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise Refused(f"it took more than {seconds} seconds to read") from None
        answer.seek(0)
        try:
            found = json.loads(answer.read(OUTPUT_BYTES + 1))
        except ValueError:  # it was stopped, or stopped itself
            logger.warning("a reading ended with status %s", process.returncode)
            raise Refused("it could not be read: reading it needs too much") from None
    if "error" in found:
        logger.warning("a file could not be read: %r", str(found.pop("error"))[:100])
    if "reason" in found:
        raise Refused(found.pop("reason"), **found)
    return dict(found["result"])


@contextlib.contextmanager
def _turn(turns: threading.Semaphore | None) -> Iterator[bool]:
    """A turn of ``turns``, or ``False`` when none came free in time."""
    mine = turns is None or turns.acquire(timeout=WAIT_SECONDS)
    try:
        yield mine
    finally:
        if mine and turns is not None:
            turns.release()


class _Handler(BaseHTTPRequestHandler):
    turns = threading.BoundedSemaphore(AT_ONCE)
    #: Scans take minutes: one at a time, so that other files still get a turn.
    scan_turn = threading.BoundedSemaphore(1)
    #: Recordings take hours: one at a time, beside the others.
    recording_turn = threading.BoundedSemaphore(1)
    #: Seconds for one read or write of the connection.
    timeout = 60
    server_version = "scf-reader"
    sys_version = ""

    def do_GET(self) -> None:
        if self.path == "/health":
            self._answer(200, {"status": "ok"})
        else:
            self._answer(404, {"reason": "not found"})

    def do_POST(self) -> None:
        parts = urlsplit(self.path)
        asked = parse_qs(parts.query)
        name, scans = (asked.get(key, [""])[0] for key in ("name", "scans"))
        length = self.headers.get("content-length", "")
        kind = named(name)
        most = min(MAX_BODY_BYTES, kind.max_bytes if kind else MAX_FILE_BYTES)
        if parts.path != "/read" or not name or not (scans or "0").isdecimal():
            self._answer(404, {"reason": "not found"})
        elif not (length.isascii() and length.isdigit()):
            self._answer(411, {"reason": "the length of the file is needed"})
        elif int(length) > most:
            self._answer(422, {"reason": f"it is larger than {most // 1_000_000} MB"})
        else:
            sound = kind is not None and kind.recording
            first = self.recording_turn if sound else self.scan_turn if scans else None
            with _turn(first) as mine, _turn(None if sound else self.turns) as ours:
                if not (mine and ours):  # before its body takes any memory
                    self._pass_over(int(length))
                    self._answer(503, {"reason": "busy"})
                    return
                try:
                    data = self.rfile.read(int(length))
                    if len(data) == int(length):  # else whoever sent it is gone
                        found = read_apart(name, data, int(scans) if scans else None)
                        self._answer(200, {"result": found})
                except Refused as exc:
                    self._answer(422, {"reason": str(exc), **vars(exc)})

    def _pass_over(self, length: int) -> None:
        """Take in a body and drop it: closing on one ends the connection before the answer."""
        while length > 0 and (part := self.rfile.read(min(length, 65_536))):
            length -= len(part)

    def _answer(self, status: int, body: dict[str, Any]) -> None:
        sent = json.dumps(body).encode()
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(sent)))
        self.end_headers()
        self.wfile.write(sent)

    def log_message(self, format: str, *args: Any) -> None:
        """Nothing: the address holds the file's name."""


def serve(host: str = "0.0.0.0", port: int = PORT) -> ThreadingHTTPServer:  # nosec B104  # in its own container
    server = ThreadingHTTPServer((host, port), _Handler)
    server.daemon_threads = True
    return server


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    serve().serve_forever()
