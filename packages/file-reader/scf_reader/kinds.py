"""The kinds of file the reader takes, by ending, and what each is read by.

To add one, write ``read(data: bytes) -> dict`` in a module of its own, raise :class:`Refused`
for a file it won't read, and name it in :data:`KINDS`. What it returns must be JSON. One with
``scans`` gets a second argument: how many pages it may read as pictures, or ``None``.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

__all__ = [
    "KINDS",
    "MAX_FILE_BYTES",
    "MAX_RECORDING_BYTES",
    "MAX_TEXT_CHARS",
    "OFFICE_MACROS",
    "OUTPUT_BYTES",
    "READER_VERSION",
    "RECORDING_SECONDS",
    "SCAN_SECONDS",
    "Kind",
    "Refused",
    "is_picture",
    "is_recording",
    "kind_of",
    "named",
]

MB = 1_000_000
#: The largest file, unless its kind says less.
MAX_FILE_BYTES = 25 * MB
#: The most text one file may hold. More is refused, not cut.
MAX_TEXT_CHARS = 2_000_000
#: The most that one answer may be. Text at its limit fits, also when it is all escaped.
OUTPUT_BYTES = 32_000_000
#: How the reasons begin that are about the time a file took: on another day it may do.
TOO_SLOW = ("it took more than", "it could not be read: reading it needs too much")

#: Goes up when a file would be read differently, so that syncs read theirs again.
READER_VERSION = 1

#: Office files that can hold a program.
OFFICE_MACROS = (".docm", ".dotm", ".xlsm", ".xltm", ".xlsb", ".pptm", ".potm", ".ppsm")


class Refused(Exception):  # what happened to the file, not a fault of the reader
    """A file that is not read; the message is the reason, for a person.

    ``later``: it can be, once something else changed. ``pages``: how many of a day's pages it
    needs. ``scanned``: how many it used to find out.
    """

    def __init__(
        self, reason: str, *, later: bool = False, pages: int = 0, scanned: int = 0
    ) -> None:
        super().__init__(reason)
        self.later, self.pages, self.scanned = later, pages, scanned


@dataclass(frozen=True)
class Kind:
    #: ``module:function``, imported only in the process that reads the file.
    handler: str
    #: Whether the file's first bytes are those of this kind.
    starts: Callable[[bytes], bool]
    max_bytes: int = MAX_FILE_BYTES
    seconds: int = 120
    memory_bytes: int = 1_000 * MB
    #: Whether it holds text to search. A repository's or an upload's other files are left alone.
    document: bool = True
    #: Whether its pages may be pictures of text or sound (#785), and whether it is nothing else.
    scans: bool = False
    picture: bool = False
    #: Whether it is sound, with 10 minutes for a page.
    recording: bool = False

    def seconds_for(self, scans: int | None) -> int:
        """The longest it may take, where ``scans`` pages of it may be read as pictures."""
        return self.seconds if scans is None or not self.scans else max(self.seconds, SCAN_SECONDS)


#: The time for a file with pages to read as pictures.
SCAN_SECONDS = 1_200
#: Writing out what is said can take longer than saying it.
RECORDING_SECONDS = 4 * 3_600
MAX_RECORDING_BYTES = 100 * MB


def _pdf(head: bytes) -> bool:
    return b"%PDF-" in head


def _zip_or_ole(head: bytes) -> bool:
    # A locked Office file is an OLE file; its reader says so.
    return head.startswith((b"PK\x03\x04", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"))


def _text(first: tuple[bytes, ...]) -> Callable[[bytes], bool]:
    return lambda head: (
        b"\0" not in head and head.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(first)
    )


KINDS: dict[str, Kind] = {
    ".pdf": Kind("scf_reader.pdf:read", _pdf, scans=True),
    ".docx": Kind("scf_reader.word:read", _zip_or_ole),
    ".pptx": Kind("scf_reader.slides:read", _zip_or_ole),
    ".xlsx": Kind("scf_reader.sheets:read", _zip_or_ole),
    # A vocabulary, for the world model's import (#787).
    ".ttl": Kind("scf_reader.vocabulary:turtle", _text((b"",)), max_bytes=5 * MB, document=False),
    ".rdf": Kind("scf_reader.vocabulary:xml", _text((b"<",)), max_bytes=5 * MB, document=False),
    ".jsonld": Kind(
        "scf_reader.vocabulary:json_ld", _text((b"{", b"[")), max_bytes=5 * MB, document=False
    ),
}


_PICTURES = {
    b"\x89PNG\r\n\x1a\n": (".png",),
    b"\xff\xd8\xff": (".jpg", ".jpeg"),
    (b"II*\0", b"MM\0*"): (".tif", ".tiff"),
}
for _start, _ends in _PICTURES.items():
    for _end in _ends:
        KINDS[_end] = Kind(
            "scf_reader.scans:read",
            partial(lambda start, head: head.startswith(start), _start),
            scans=True,
            picture=True,
        )


def _mp3(head: bytes) -> bool:
    return head.startswith(b"ID3") or (head[:1] == b"\xff" and head[1:2] >= b"\xe0")


_SOUNDS: dict[str, Callable[[bytes], bool]] = {
    ".wav": lambda head: head.startswith(b"RIFF") and head[8:12] == b"WAVE",
    ".mp3": _mp3,
    ".m4a": lambda head: head[4:8] == b"ftyp",
    ".ogg": lambda head: head.startswith(b"OggS"),
    ".flac": lambda head: head.startswith(b"fLaC"),
}
for _end, _is in _SOUNDS.items():
    KINDS[_end] = Kind(
        "scf_reader.recordings:read",
        _is,
        max_bytes=MAX_RECORDING_BYTES,
        seconds=RECORDING_SECONDS,
        memory_bytes=6_000 * MB,  # of addresses: the models and two hours of sound take 2.5
        scans=True,
        recording=True,
    )


def named(name: str) -> Kind | None:
    """The kind of a file by its name alone."""
    return KINDS.get(os.path.splitext(name)[1].lower())


def is_recording(name: str) -> bool:
    """Whether a file of this name is sound."""
    kind = named(name)
    return kind is not None and kind.recording


def is_picture(name: str) -> bool:
    """Whether a file of this name is read only where scans are."""
    kind = named(name)
    return kind is not None and kind.picture


def kind_of(name: str, data: bytes) -> Kind:
    """What reads the file called ``name``, or :class:`Refused` with the reason why nothing does."""
    suffix = os.path.splitext(name)[1].lower()
    if suffix in OFFICE_MACROS:
        raise Refused("a file with macros is not read; save it without them")
    kind = KINDS.get(suffix)
    if kind is None:
        raise Refused(f"{suffix or 'a file without an ending'} can't be read")
    if len(data) > kind.max_bytes:
        raise Refused(f"it is larger than {kind.max_bytes // MB} MB")
    if not kind.starts(data[:1024]):
        raise Refused(f"what is in it is not what its ending, {suffix}, says")
    return kind
