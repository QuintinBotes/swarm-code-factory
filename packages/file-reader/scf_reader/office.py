"""What every Office file is: a zip archive of XML, which may not be what it says it is."""

from __future__ import annotations

import io
import zipfile

from scf_reader.kinds import Refused

__all__ = ["checked"]

MAX_EXPANDED = 200_000_000
MAX_ENTRIES = 10_000
#: An entry of a megabyte or more that was packed over 100 times smaller is a trap.
MAX_RATIO = 100
_LARGE = 1_000_000


def checked(data: bytes, main: str) -> io.BytesIO:
    """The file, once it is known to hold ``main``, to have no macros and to stay small."""
    if not data.startswith(b"PK"):
        locked = "EncryptedPackage".encode("utf-16-le") in data
        raise Refused(
            "it is locked with a password"
            if locked
            else "what is in it is not what its ending says: it is an older Office file"
        )
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        types = b""
        if "[Content_Types].xml" in archive.namelist():
            with archive.open("[Content_Types].xml") as part:
                types = part.read(_LARGE)
    if any(entry.flag_bits & 1 for entry in entries):
        raise Refused("it is locked with a password")
    names = {entry.filename.lower() for entry in entries}
    if main.lower() not in names:
        raise Refused("what is in it is not what its ending says")
    if any(name.endswith("vbaproject.bin") for name in names) or b"macroEnabled" in types:
        raise Refused("a file with macros is not read; save it without them")
    # What an archive says of an entry's size is a limit too: no more of it is unpacked.
    if (
        len(entries) > MAX_ENTRIES
        or sum(entry.file_size for entry in entries) > MAX_EXPANDED
        or any(
            entry.file_size > _LARGE and entry.file_size > MAX_RATIO * max(entry.compress_size, 1)
            for entry in entries
        )
    ):
        raise Refused("it expands to far more than its size")
    return io.BytesIO(data)
