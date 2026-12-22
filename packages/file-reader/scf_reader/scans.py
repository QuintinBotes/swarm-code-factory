"""The words in a picture or in a scanned page, by Tesseract (#785).

Tesseract is in the optional image only (``deploy/docker/file-reader.Dockerfile``). It gets a
picture that Pillow or PDFium drew, never the file itself.
"""

from __future__ import annotations

import csv
import io
import re
import shutil
import subprocess
from typing import Any

from PIL import Image, ImageSequence, UnidentifiedImageError

from scf_reader.kinds import Refused
from scf_reader.marks import UNSURE, page_mark, plain

__all__ = ["DPI", "MAX_PIXELS", "MAX_SCANNED", "check", "read", "words_in"]

#: What Tesseract is made for.
DPI = 300
#: The most pages of one file: at a few seconds each, they fit in its time.
MAX_SCANNED = 200
#: An A3 page at 300 dpi has 17 million.
MAX_PIXELS = 40_000_000
#: A picture that is smaller either way, such as an icon, holds no text worth reading.
MIN_SIDE = 100
#: Of 100: Tesseract's own number for how sure it is of a word.
UNSURE_UNDER = 60
LANGUAGES = "eng+chi_sim"
_FORMATS = ("PNG", "JPEG", "TIFF")
#: Chinese is written without spaces, and Tesseract calls each sign a word.
_NO_SPACE = re.compile(
    r"(?<=[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]) (?=[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef])"
)


def check(pages: int, left: int) -> None:
    """Refuse a file with ``pages`` to read this way, if only ``left`` are allowed today."""
    if pages > MAX_SCANNED:
        raise Refused(f"it has more than {MAX_SCANNED} scanned pages")
    if shutil.which("tesseract") is None:
        raise Refused("reading scans is not set up: the file reader has no Tesseract", later=True)
    if pages > left:
        raise Refused("the daily limit is reached", later=True, pages=pages)


def read(data: bytes, left: int | None) -> dict[str, Any]:
    """A picture file; a TIFF may hold several pages."""
    if left is None:
        raise Refused("pictures are read only when an admin has switched that on")
    # It would only warn at this many, and refuse at twice as many.
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS // 2
    try:
        with Image.open(io.BytesIO(data), formats=_FORMATS) as picture:
            if min(picture.size) < MIN_SIDE:
                raise Refused("it is too small to hold text")
            count = getattr(picture, "n_frames", 1)
            check(count, left)
            pages = [words_in(frame.convert("L")) for frame in ImageSequence.Iterator(picture)]
    except Image.DecompressionBombError:
        raise Refused(f"it has more than {MAX_PIXELS // 1_000_000} million dots") from None
    except UnidentifiedImageError:
        raise Refused("it is broken: it could not be read") from None
    if not any(pages):
        raise Refused("there is no text in it", scanned=count)
    if count > 1:
        pages = [f"{page_mark(number)}\n\n{text}".strip() for number, text in enumerate(pages, 1)]
    return {"text": "\n\n".join(pages), "notes": [], "scanned": count}


def words_in(picture: Image.Image) -> str:
    """The paragraphs of a grey picture; a word that may be wrong has :data:`UNSURE` after it."""
    given = io.BytesIO()
    picture.save(given, "PPM")
    done = subprocess.run(  # nosec B603 B607  # fixed argv; the picture is its input
        ["tesseract", "stdin", "stdout", "-l", LANGUAGES, "--dpi", str(DPI), "tsv"],
        input=given.getvalue(),
        capture_output=True,
        check=True,
    )
    return paragraphs(done.stdout.decode("utf-8", "replace"))


def paragraphs(table: str) -> str:
    """Tesseract's table of words as text."""
    found: dict[tuple[str, ...], list[str]] = {}
    for row in csv.DictReader(io.StringIO(table), delimiter="\t", quoting=csv.QUOTE_NONE):
        word = plain(row.get("text") or "").strip()
        sure = float(row.get("conf") or -1)
        if word and sure >= 0:
            place = tuple(row[key] for key in ("page_num", "block_num", "par_num"))
            found.setdefault(place, []).append(word if sure >= UNSURE_UNDER else word + UNSURE)
    return "\n\n".join(_NO_SPACE.sub("", " ".join(words)) for words in found.values())
