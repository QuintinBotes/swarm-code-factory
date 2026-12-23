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

from scf_reader.kinds import MAX_TEXT_CHARS, Refused

MEMORY_BYTES = 1_000_000_000
#: The most that one answer may be. Text at its limit fits, also when it is all escaped.
OUTPUT_BYTES = 32_000_000


def _limit(kind: int, value: int) -> None:
    # macOS has some of these limits and refuses to set them; the service runs on Linux.
    with contextlib.suppress(ValueError, OSError):
        resource.setrlimit(kind, (value, value))


def _limits(seconds: int) -> None:
    _limit(resource.RLIMIT_AS, MEMORY_BYTES)
    _limit(resource.RLIMIT_CORE, 0)
    _limit(resource.RLIMIT_CPU, seconds)
    _limit(resource.RLIMIT_FSIZE, OUTPUT_BYTES)
    _limit(resource.RLIMIT_NPROC, 0)  # it starts no other program


def _read(handler: str, data: bytes) -> dict[str, object]:
    module, _, function = handler.partition(":")
    try:
        result = getattr(importlib.import_module(module), function)(data)
        if len(result.get("text", "")) > MAX_TEXT_CHARS:
            raise Refused(f"it holds more than {MAX_TEXT_CHARS:,} characters of text")
    except Refused as exc:
        return {"reason": str(exc)}
    except MemoryError:
        return {"reason": "it needs too much memory to read"}
    except Exception as exc:  # a parser's own trouble with a file from anywhere
        return {
            "reason": "it is broken: it could not be read",
            "error": f"{module}: {type(exc).__name__}",  # never its text
        }
    return {"result": result}


def main() -> None:
    handler, seconds = sys.argv[1], int(sys.argv[2])
    _limits(seconds)
    logging.disable()  # nobody reads it, and making it takes time
    answer = json.dumps(_read(handler, sys.stdin.buffer.read())).encode()
    sys.stdout.buffer.write(answer)
    sys.stdout.buffer.flush()
    os._exit(0)  # nothing a parser left behind runs


if __name__ == "__main__":
    main()
