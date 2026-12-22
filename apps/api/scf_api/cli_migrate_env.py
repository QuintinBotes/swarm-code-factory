"""``scf-cli admin migrate-env <file>``: rename an env file's ``FORGE_*`` keys to ``SCF_*`` (#595).

Only the key of each ``FORGE_X=...`` assignment (``export`` allowed) changes. Values,
comments, blank lines and every other line are kept byte for byte, and the original
file is copied to ``<file>.bak`` first. A file that already sets ``SCF_X`` next to
``FORGE_X`` is refused unchanged: the two would collide, and only the operator knows
which value is meant. Running it again on a migrated file changes nothing.
"""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

from scf_contracts.env import NEW_PREFIX, OLD_PREFIX

COMMAND = "migrate-env"
_KEY = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)(?=\s*=)", re.MULTILINE)


class MigrateEnvRefused(Exception):
    """The file cannot be migrated as it is; nothing was written."""


def migrate_text(text: str) -> tuple[str, list[str]]:
    """``text`` with each ``FORGE_X=`` key renamed ``SCF_X=``, and the old names renamed."""
    keys = {match[2] for match in _KEY.finditer(text)}
    old = sorted(key for key in keys if key.startswith(OLD_PREFIX))
    clashes = [key for key in old if NEW_PREFIX + key[len(OLD_PREFIX) :] in keys]
    if clashes:
        raise MigrateEnvRefused(
            "already set under the new name too: "
            + ", ".join(f"{key} and {NEW_PREFIX}{key[len(OLD_PREFIX) :]}" for key in clashes)
            + "; keep one of each pair and run again"
        )

    def rename(match: re.Match[str]) -> str:
        key = match[2]
        if key.startswith(OLD_PREFIX):
            key = NEW_PREFIX + key[len(OLD_PREFIX) :]
        return match[1] + key

    return _KEY.sub(rename, text), old


def migrate_file(path: Path) -> list[str]:
    """Rewrite ``path`` in place after copying it to ``<path>.bak``; the renamed keys."""
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    migrated, renamed = migrate_text(text)
    if not renamed:
        return []
    backup = path.with_name(path.name + ".bak")
    if backup.exists():
        raise MigrateEnvRefused(f"{backup} already exists; move it away and run again")
    shutil.copy2(path, backup)  # keeps the mode: env files hold secrets
    with path.open("w", encoding="utf-8", newline="") as out:
        out.write(migrated)
    return renamed


def run(path: str) -> int:
    target = Path(path)
    try:
        renamed = migrate_file(target)
    except (OSError, UnicodeDecodeError, MigrateEnvRefused) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not renamed:
        print(f"{target}: no {OLD_PREFIX}* keys, nothing to do")
        return 0
    # Names only, never values.
    print(f"{target}: renamed {len(renamed)} keys (backup: {target.name}.bak)")
    for key in renamed:
        print(f"  {key} -> {NEW_PREFIX}{key[len(OLD_PREFIX) :]}")
    return 0
