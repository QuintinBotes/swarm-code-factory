"""Keep the packages a policy's ``setup`` downloaded, for later sandboxes (#693).

An entry belongs to one workspace, repository, setup and set of lockfiles. Nothing a run
writes reaches another unnoticed:

- Only a new run's setup makes an entry, from its base commit, before the agent acts.
- A commit reads an entry only of one of its own ancestors, so packages a branch brought in
  stay on that branch until it merges.
- No sandbox mounts an entry: each one gets a copy, and the recorded output names its commit.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from scf_contracts import PolicySetup

logger = logging.getLogger(__name__)

#: The files that pin what a setup installs. A repository with none has no cache.
LOCKFILES = {
    "Cargo.lock",
    "go.sum",
    "npm-shrinkwrap.json",
    "package-lock.json",
    "packages.lock.json",
    "pnpm-lock.yaml",
    "poetry.lock",
    "requirements.txt",
    "uv.lock",
    "yarn.lock",
}

#: How many of one repository's entries stay: the last ones used.
# shortcut: no limit on the size of an entry, add one when the worktree volume fills up
KEPT = 3

_FAILURES = (OSError, subprocess.SubprocessError)


def _git(git_dir: Path, *args: str) -> str:
    return subprocess.run(  # nosec B603 B607  # git with an argv list; no shell
        ["git", f"--git-dir={git_dir}", *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout


def _copy(source: Path, target: Path) -> None:
    # ``cp`` follows no link and opens no pipe or device a setup may have left.
    subprocess.run(  # nosec B603 B607  # fixed argv, no shell
        ["cp", "-a", str(source), str(target)], check=True, capture_output=True, timeout=600
    )


@dataclass(frozen=True)
class DepsCache:
    """One repository's entries, at one commit's lockfiles."""

    git_dir: Path
    folder: Path
    lock: str
    commit: str

    @classmethod
    def of(
        cls,
        git_dir: Path,
        setup: PolicySetup,
        *,
        root: str,
        workspace_id: uuid.UUID,
        image: str | None,
    ) -> DepsCache | None:
        """The cache for the checkout whose repository, on the worker's side, is ``git_dir``.
        ``None`` when no lockfile pins what the setup installs."""
        try:
            commit = _git(git_dir, "rev-parse", "HEAD").strip()
            repository = _git(
                git_dir, "rev-parse", "--path-format=absolute", "--git-common-dir"
            ).strip()
            tree = _git(git_dir, "ls-tree", "-r", "-z", commit).split("\0")
        except _FAILURES:
            return None
        locks = [e for e in tree if PurePosixPath(e.partition("\t")[2]).name in LOCKFILES]
        if not locks:
            return None
        key = _sha([repository, setup.command, sorted(setup.registries), image])
        folder = Path(root) / "deps-cache" / str(workspace_id) / key
        return cls(git_dir, folder, _sha(locks), commit)

    def restore(self, deps: Path) -> str | None:
        """Copy the newest entry this commit may read into the empty ``deps``; its commit."""
        for entry in self._entries():
            lock, _, commit = entry.name.partition("-")
            if lock != self.lock or not self._descends_from(commit):
                continue
            try:
                _copy(entry / "deps", deps)
                os.utime(entry)  # the last used stay
                return commit
            except _FAILURES:  # removed meanwhile, or no space: the setup downloads instead
                logger.warning("the dependency cache could not be read", exc_info=True)
                shutil.rmtree(deps, ignore_errors=True)
        return None

    def save(self, deps: Path) -> None:
        """Keep a copy of ``deps``, which no sandbox mounts any more."""
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            making = Path(tempfile.mkdtemp(prefix=".making-", dir=self.folder))
        except OSError:
            logger.warning("the dependency cache could not be written", exc_info=True)
            return
        try:
            _copy(deps, making / "deps")
            making.rename(self.folder / f"{self.lock}-{self.commit}")
        except _FAILURES:  # another run was first, or no space
            logger.warning("the dependency cache could not be written", exc_info=True)
        finally:
            shutil.rmtree(making, ignore_errors=True)
        for old in self._entries()[KEPT:]:
            shutil.rmtree(old, ignore_errors=True)

    def _entries(self) -> list[Path]:
        with suppress(OSError):
            found = [e for e in self.folder.iterdir() if not e.name.startswith(".")]
            return sorted(found, key=lambda e: e.stat().st_mtime, reverse=True)
        return []

    def _descends_from(self, commit: str) -> bool:
        try:
            _git(self.git_dir, "merge-base", "--is-ancestor", commit, self.commit)
        except _FAILURES:
            return False
        return True


def _sha(parts: object) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()
