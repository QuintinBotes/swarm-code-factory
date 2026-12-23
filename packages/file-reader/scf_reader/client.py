"""Asking the file reader for what is in a file.

The errors mean different things: :class:`FileRefusedError` says that this file can't be read,
so asking again won't help; :class:`FileWaitsError` that this one can be, but not now;
:class:`ReaderUnavailableError` says nothing about the file, unless it is a
:class:`ReaderLostError`.
"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import quote

import httpx

from scf_reader.kinds import KINDS, SCAN_SECONDS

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


class ReaderUnavailableError(RuntimeError):
    """There is no reader, or it is down or busy. Try the same file later."""


class ReaderLostError(ReaderUnavailableError):
    """The reader had this file and never answered: it may be what stopped the reader."""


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
    name: str,
    data: bytes,
    *,
    scans: int | None = None,
    url: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """What is in the file ``data`` called ``name``: for a document, its ``text``.

    ``text`` is Markdown. A line ``<!-- page 12 -->`` says where what follows it is from.
    ``url`` is ``SCF_FILE_READER_URL`` when it is left out. With ``scans``, up to that many of
    its pages may be read as pictures, and ``scanned`` says how many were (#785).
    """
    base = (url if url is not None else os.environ.get(READER_URL_ENV, "")).rstrip("/")
    if not base:
        raise ReaderUnavailableError("the file reader is not set up")
    # Its turn, the reading itself, and some room.
    longest = max(kind.seconds for kind in KINDS.values())
    seconds = (longest if scans is None else SCAN_SECONDS) + 90
    asked = f"name={quote(name, safe='')}" + ("" if scans is None else f"&scans={scans}")
    try:
        with httpx.Client(
            transport=transport, trust_env=False, timeout=httpx.Timeout(seconds, connect=5)
        ) as client:
            answer = client.post(f"{base}/read?{asked}", content=data)
        found = answer.json()
    except (
        httpx.NetworkError,
        httpx.ReadTimeout,
        httpx.WriteTimeout,
        httpx.RemoteProtocolError,
    ) as exc:
        if isinstance(exc, httpx.ConnectError):
            raise ReaderUnavailableError("the file reader did not answer") from exc
        raise ReaderLostError("the file reader stopped while it read this file") from exc
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        raise ReaderUnavailableError("the file reader did not answer") from exc
    if answer.status_code == 422:
        reason = str(found.get("reason") or "it could not be read")
        refused = FileWaitsError(reason) if found.get("later") else FileRefusedError(reason)
        refused.scanned = int(found.get("scanned", 0))
        if isinstance(refused, FileWaitsError):
            refused.pages = int(found.get("pages", 0))
        raise refused
    if answer.status_code != 200:
        raise ReaderUnavailableError("the file reader is busy")
    return dict(found["result"])
