"""Asking the file reader for what is in a file.

The errors mean different things: :class:`FileRefusedError` says that this file can't be read,
so asking again won't help; :class:`FileWaitsError` that this one can be, but not now;
:class:`ReaderUnavailableError` says nothing about the file, unless it is a
:class:`ReaderLostError`.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any
from urllib.parse import quote

import httpcore
import httpx

from scf_reader.kinds import KINDS, MAX_TEXT_CHARS, OUTPUT_BYTES, named
from scf_reader.timed import Clock, TimedTransport

__all__ = [
    "READER_URL_ENV",
    "FileRefusedError",
    "FileWaitsError",
    "ReaderLostError",
    "ReaderUnavailableError",
    "ask_reader",
    "readable",
]

READER_URL_ENV = "SCF_FILE_READER_URL"
MAX_REASON = 500
#: Beside the reading itself: the wait for its turn, and some room.
MORE_SECONDS = 90
_NO_USE = "the file reader gave no answer that can be used"


class ReaderUnavailableError(RuntimeError):
    """There is no reader, or it is down or busy. Try the same file later."""


class ReaderLostError(ReaderUnavailableError):
    """The reader had this file and gave no answer that can be used: the file may be why."""


class FileRefusedError(ValueError):
    """The reader won't read this file; the message is the reason, for a person.

    ``scanned`` is how many of its pages it read as pictures to find out.
    """

    scanned = 0


class FileWaitsError(FileRefusedError):
    """The reader can't read this file yet. ``pages`` is how many of a day's pages it needs."""

    pages = 0


def readable(name: str) -> bool:
    """Whether a file of this name is a document for the reader."""
    kind = KINDS.get(os.path.splitext(name)[1].lower())
    return kind is not None and kind.document


def ask_reader(
    name: str, data: bytes, *, scans: int | None = None, url: str | None = None
) -> dict[str, Any]:
    """What is in the file ``data`` called ``name``: for a document, its ``text``.

    ``text`` is Markdown. A line ``<!-- page 12 -->`` says where what follows it is from.
    ``url`` is ``SCF_FILE_READER_URL`` when it is left out. With ``scans``, up to that many of
    its pages may be read as pictures, and ``scanned`` says how many were (#785). Ten minutes of
    a recording are a page.
    """
    base = (url if url is not None else os.environ.get(READER_URL_ENV, "")).rstrip("/")
    if not base:
        raise ReaderUnavailableError("the file reader is not set up")
    clock = Clock()
    kind = named(name)
    seconds = (kind.seconds_for(scans) if kind else 0) + MORE_SECONDS
    asked = f"name={quote(name, safe='')}" + ("" if scans is None else f"&scans={scans}")
    clock.until = time.monotonic() + seconds
    sent = {"accept-encoding": "identity"}  # so that the limit is on what is unpacked too
    try:
        with (
            httpx.Client(
                transport=TimedTransport(clock),
                trust_env=False,
                timeout=httpx.Timeout(seconds, connect=5),
            ) as client,
            client.stream("POST", f"{base}/read?{asked}", content=data, headers=sent) as answer,
        ):
            status, body = answer.status_code, _body(answer)
    except (httpcore.ConnectError, httpcore.ConnectTimeout, httpx.InvalidURL) as exc:
        raise ReaderUnavailableError("the file reader did not answer") from exc
    except (httpcore.NetworkError, httpcore.TimeoutException, httpcore.RemoteProtocolError) as exc:
        raise ReaderLostError("the file reader stopped while it read this file") from exc
    except (httpcore.ProtocolError, httpcore.UnsupportedProtocol, httpx.HTTPError) as exc:
        raise ReaderUnavailableError("the file reader did not answer") from exc
    if status not in (200, 422):
        raise ReaderUnavailableError("the file reader is busy")
    try:
        found = json.loads(body)
        if status == 422:
            reason = str(found.get("reason") or "it could not be read")[:MAX_REASON]
            refused = FileWaitsError(reason) if found.get("later") else FileRefusedError(reason)
            refused.scanned = _count(found, "scanned")
            if isinstance(refused, FileWaitsError):
                refused.pages = _count(found, "pages")
        else:
            result = dict(found["result"])
            text = result["text"] if readable(name) else ""
            if not isinstance(text, str):
                raise TypeError
            _count(result, "scanned")
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
        raise ReaderLostError(_NO_USE) from exc
    if status == 422:
        raise refused
    if len(text) > MAX_TEXT_CHARS:
        raise FileRefusedError(f"it holds more than {MAX_TEXT_CHARS:,} characters of text")
    return result


def _count(found: dict[str, Any], name: str) -> int:
    count = found.get(name, 0)
    if not isinstance(count, int) or count < 0:
        raise TypeError
    return count


def _body(answer: httpx.Response) -> bytes:
    """All of an answer that isn't packed and isn't larger than the reader's own limit."""
    if answer.headers.get("content-encoding", "identity") != "identity":
        raise ReaderLostError(_NO_USE)
    body = bytearray()
    for part in answer.iter_raw():
        body += part
        if len(body) > OUTPUT_BYTES:
            raise ReaderLostError(_NO_USE)
    return bytes(body)
