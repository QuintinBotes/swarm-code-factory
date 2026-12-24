"""Rename the ``FORGE_*`` environment variables to ``SCF_*`` across the tree (#595).

Run from the repository root::

    uv run python scripts/rename_env_prefix.py           # rewrite
    uv run python scripts/rename_env_prefix.py --check   # list files left to rewrite
    uv run ruff format .                                # shorter names let some lines join

Idempotent: a second run changes nothing, so it can be re-run on the latest main
just before merge instead of resolving conflicts with in-flight branches by hand.

- ``FORGE_X`` becomes ``SCF_X`` wherever it stands alone, and so do patterns such as
  ``FORGE_*`` and ``FORGE_{name}``. A name that only ends in ``FORGE_...``
  (``TERVIN_FORGE_TOKEN``, read by another project) and a quoted bare prefix are left alone.
- Compose files keep reading the old name during the overlap:
  ``${FORGE_X:-default}`` becomes ``${SCF_X:-${FORGE_X:-default}}``. A required one
  becomes ``${SCF_X:?message}`` only: Compose before 5.1 reads the fallback even when
  the new name is set, and stops on it.
- Dockerfiles do the same for build arguments: ``ARG FORGE_X=default`` gains
  ``ARG SCF_X=${FORGE_X}`` and the rest of the file uses ``SCF_X``.
- Skipped: the fallback helpers and their tests, this script and its test, the
  workflows under ``.github/`` (the maintainer edits those), and every path
  ``tests/rename_allowlist.toml`` exempts from renames (history, the alias document).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: Files that must keep reading or describing the old names.
SKIP = (
    ".github/",
    "packages/contracts/scf_contracts/env.py",
    "packages/contracts/tests/test_env.py",
    "scripts/lib/scf-env.sh",
    "tests/test_scf_env_sh.py",
    "apps/api/scf_api/cli_migrate_env.py",
    "apps/api/tests/test_cli_migrate_env.py",
    "apps/api/tests/test_settings_env_prefix.py",
    "deploy/helm/tests/test_env_prefix_alias.py",
    "docs/self-hosting/testing-installs.md",  # names the repository's CI secrets
    "scripts/rename_env_prefix.py",
    "tests/test_rename_env_prefix.py",
)

#: A stand-alone ``FORGE_``: a name, a pattern (``FORGE_*``, ``FORGE_{name}``) or the
#: prefix in prose. A bare ``"FORGE_"`` string is the fallback code's own literal.
OLD = re.compile(r"(?<![A-Za-z0-9_])FORGE_(?![\"'])")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
OPERATOR = re.compile(r":?[-?+]")
ARG = re.compile(r"^ARG FORGE_([A-Z0-9_]+)(=.*)?$")


def rename(text: str) -> str:
    return OLD.sub("SCF_", text)


def _close(text: str, start: int) -> int:
    """Index of the ``}`` matching the ``{`` at ``start``."""
    depth = 0
    for index in range(start, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return index
    raise ValueError(f"unbalanced braces after offset {start}")


def _rest(rest: str) -> str:
    """A reference's operator and its default or message, with references inside rewritten."""
    match = OPERATOR.match(rest)
    if not match:
        return rest
    return match[0] + compose(rest[match.end() :])


def _reference(inner: str) -> str:
    """``${inner}`` rewritten: an old name reads the new one first, then itself."""
    name = NAME.match(inner)
    if not name:
        return "${" + rename(inner) + "}"
    var, rest = name[0], inner[name.end() :]
    if var.startswith("SCF_"):
        wrapped = f":-${{FORGE_{var[4:]}"
        if rest.startswith(wrapped) and _close(rest, 2) == len(rest) - 1:
            return f"${{{var}:-${{FORGE_{var[4:]}" + _rest(rest[len(wrapped) : -1]) + "}}"
    if var.startswith("FORGE_") and rest.startswith((":?", "?")):
        return f"${{SCF_{var[6:]}" + _rest(rest) + "}"
    if var.startswith("FORGE_"):
        return f"${{SCF_{var[6:]}:-${{{var}" + _rest(rest) + "}}"
    return "${" + var + _rest(rest) + "}"


def compose(text: str) -> str:
    """A Compose file: plain names renamed, each ``${FORGE_X...}`` given the new name first."""
    out: list[str] = []
    index = 0
    while (start := text.find("${", index)) != -1:
        if start and text[start - 1] == "$":  # $${...}: the container's shell, not Compose
            out.append(rename(text[index : start + 2]))
            index = start + 2
            continue
        end = _close(text, start + 1)
        out.append(rename(text[index:start]))
        out.append(_reference(text[start + 2 : end]))
        index = end + 1
    out.append(rename(text[index:]))
    return "".join(out)


def without_fallbacks(text: str) -> str:
    """The inverse of :func:`compose`: ``${SCF_X:-${FORGE_X...}}`` back to ``${SCF_X...}``.

    Tests that check a Compose file's text read it through this, so they hold
    with and without the overlap; removing the old names in 0.2.0 applies it.
    """
    out: list[str] = []
    index = 0
    while (start := text.find("${", index)) != -1:
        end = _close(text, start + 1)
        inner = text[start + 2 : end]
        name = NAME.match(inner)
        if name and name[0].startswith("SCF_"):
            rest = inner[name.end() :]
            wrapped = f":-${{FORGE_{name[0][4:]}"
            if rest.startswith(wrapped) and _close(rest, 2) == len(rest) - 1:
                inner = name[0] + rest[len(wrapped) : -1]
        out.append(text[index:start] + "${" + without_fallbacks(inner) + "}")
        index = end + 1
    out.append(text[index:])
    return "".join(out)


def dockerfile(text: str) -> str:
    """A Dockerfile: ``ARG FORGE_X`` is kept and ``ARG SCF_X=${FORGE_X}`` follows it."""
    lines = text.split("\n")
    out: list[str] = []
    index = 0
    while index < len(lines):
        match = ARG.match(lines[index])
        if match:
            pair = f"ARG SCF_{match[1]}=${{FORGE_{match[1]}}}"
            out += [lines[index], pair]
            index += 2 if index + 1 < len(lines) and lines[index + 1] == pair else 1
            continue
        out.append(rename(lines[index]))
        index += 1
    return "\n".join(out)


def rewrite(path: str, text: str) -> str:
    name = Path(path).name
    if path.startswith("deploy/") and re.fullmatch(r"docker-compose[\w.-]*\.ya?ml", name):
        return compose(text)
    if "Dockerfile" in name:
        return dockerfile(text)
    return rename(text)


def _exempt() -> tuple[str, ...]:
    allowlist = tomllib.loads((ROOT / "tests" / "rename_allowlist.toml").read_text("utf-8"))
    return SKIP + tuple(entry["path"] for entry in allowlist["paths"])


def _tracked() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout
    return [path for path in out.split("\0") if path]


def plan() -> dict[str, str]:
    """Every file the rename would change, with its new text."""
    exempt = _exempt()
    changes = {}
    for path in _tracked():
        if path.startswith(exempt):
            continue
        try:
            text = (ROOT / path).read_bytes().decode("utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        if "FORGE_" in text and (new := rewrite(path, text)) != text:
            changes[path] = new
    return changes


def pending() -> list[str]:
    return sorted(plan())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="list files left to rewrite")
    args = parser.parse_args(argv)
    changes = plan()
    if args.check:
        for path in sorted(changes):
            print(path)
        return 1 if changes else 0
    for path, text in changes.items():
        (ROOT / path).write_bytes(text.encode("utf-8"))  # keeps line endings
    print(f"rewrote {len(changes)} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
