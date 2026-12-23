"""The process that reads one file, and nothing after it: ``python -I -m scf_reader.child``.

The file comes in on standard input. Out goes one JSON object, with the ``result`` or the
``reason`` why there is none, with the kind of ``error`` when a parser failed.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import logging
import os
import resource
import sys

from scf_reader.kinds import MAX_RECORDING_BYTES, MAX_TEXT_CHARS, Refused

#: The most that one answer may be. Text at its limit fits, also when it is all escaped.
OUTPUT_BYTES = 32_000_000


def _limit(kind: int, value: int) -> None:
    # macOS has some of these limits and refuses to set them; the service runs on Linux.
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(kind, (value, value))


def _limits(seconds: int, memory: int, *, programs: bool = False) -> None:
    _limit(resource.RLIMIT_AS, memory)
    _limit(resource.RLIMIT_CORE, 0)
    _limit(resource.RLIMIT_CPU, 2 * seconds)  # speech takes two threads
    # ffmpeg reads a recording from a file of its own.
    _limit(resource.RLIMIT_FSIZE, MAX_RECORDING_BYTES if programs else OUTPUT_BYTES)
    if not programs:  # else the container's own limit holds: this one counts all of the host's
        _limit(resource.RLIMIT_NPROC, 0)


def _read(handler: str, data: bytes, *scans: int | None) -> dict[str, object]:
    module, _, function = handler.partition(":")
    try:
        result = getattr(importlib.import_module(module), function)(data, *scans)
        if len(result.get("text", "")) > MAX_TEXT_CHARS:
            raise Refused(f"it holds more than {MAX_TEXT_CHARS:,} characters of text")
    except Refused as exc:
        return {"reason": str(exc)} | {name: value for name, value in vars(exc).items() if value}
    except MemoryError:
        return {"reason": "it needs too much memory to read"}
    except Exception as exc:  # a parser's own trouble with a file from anywhere
        return {
            "reason": "it is broken: it could not be read",
            "error": f"{module}: {type(exc).__name__}",  # never its text
        }
    return {"result": result}


def main() -> None:
    handler, seconds, memory, *scans = sys.argv[1:]
    allowed = [int(pages) if pages else None for pages in scans]
    _limits(int(seconds), int(memory), programs=any(pages is not None for pages in allowed))
    logging.disable()  # nobody reads it, and making it takes time
    answer = json.dumps(_read(handler, sys.stdin.buffer.read(), *allowed)).encode()
    sys.stdout.buffer.write(answer)
    sys.stdout.buffer.flush()
    os._exit(0)  # nothing a parser left behind runs


if __name__ == "__main__":
    main()
