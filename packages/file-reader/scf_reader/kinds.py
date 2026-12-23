"""The kinds of file the reader takes, by ending, and what each is read by.

To add one, write ``read(data: bytes) -> dict`` in a module of its own, raise :class:`Refused`
for a file it won't read, and name it in :data:`KINDS`. What it returns must be JSON.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass

__all__ = [
    "KINDS",
    "MAX_FILE_BYTES",
    "MAX_TEXT_CHARS",
    "OFFICE_MACROS",
    "OUTPUT_BYTES",
    "READER_VERSION",
    "Kind",
    "Refused",
    "kind_of",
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
    """A file that is not read; the message is the reason, for a person."""


@dataclass(frozen=True)
class Kind:
    #: ``module:function``, imported only in the process that reads the file.
    handler: str
    #: Whether the file's first bytes are those of this kind.
    starts: Callable[[bytes], bool]
    max_bytes: int = MAX_FILE_BYTES
    seconds: int = 120
    #: Whether it holds text to search. A repository's or an upload's other files are left alone.
    document: bool = True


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
    ".pdf": Kind("scf_reader.pdf:read", _pdf),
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
