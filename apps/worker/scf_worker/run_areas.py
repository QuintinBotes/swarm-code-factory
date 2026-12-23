"""Each run unit's own area of the worktree volume, whatever launches the unit (#240, #241).

Before a unit starts the worker clears any area an earlier launch of the run left and
clones its repository's mirror into ``runs/<run>`` (``--shared``: the objects stay in the
mirror; never a hardlinked clone, whose object files the unit would own). The unit works
there and leaves the commits it added to its branch in one ``git bundle`` file; at
close-out the worker copies that file out, verifies it and fetches the branch from the
copy into its mirror, fast-forward only. It never reads the area's repositories, whose
object stores the unit could point elsewhere.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path

from scf_contracts import env as scf_env
from scf_worker.dispatch import mirrors_dir, split_repo_name
from scf_worker.run_executor import ExecutorUnavailable
from scf_worker.run_main import RUN_BUNDLE_ENV, RUN_PROCESS_ALLOWED_ENV

__all__ = [
    "BUNDLE_NAME",
    "RUNS_DIR",
    "RUN_UNIT_LABEL",
    "RunAreas",
    "positive_number",
    "repository_mirror",
    "run_area",
    "unit_env",
]

#: Distinct from the sandbox label (``scf.sandbox``): neither reaper touches the other's.
RUN_UNIT_LABEL = "scf.run_unit"
#: The process settings the image sets for its own user; the worker's would override them.
IMAGE_ENV = frozenset({"PATH", "HOME", "LANG", "TMPDIR"})
#: Each run's area of the worktree volume (``scf_worker.run_unit_proxy.RUNS_DIR``).
RUNS_DIR = "runs"
#: A branch the worker fetches back: a plain name git would also accept as a ref.
_BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}")
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_GIT = ("git", "-c", "core.hooksPath=/dev/null")
_GIT_TIMEOUT = 300.0
#: The file in a run's area where its unit leaves its branch's new commits.
BUNDLE_NAME = "branch.bundle"
MAX_BUNDLE_BYTES = 1024 * 1024 * 1024


def _git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(  # nosec B603 B607  # fixed argv, no shell
        [*_GIT, *args], cwd=cwd, check=True, capture_output=True, text=True, timeout=_GIT_TIMEOUT
    ).stdout.strip()


def _copy_bundle(source: Path, target: Path) -> bool:
    """Copy the unit's bundle to ``target``; ``False`` when it left none.

    Only a plain file, never through a link, and at most ``MAX_BUNDLE_BYTES``.
    """
    try:
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as reading:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("the run's bundle is not a plain file")
        with target.open("wb") as writing:
            while chunk := reading.read(1024 * 1024):
                if writing.tell() + len(chunk) > MAX_BUNDLE_BYTES:
                    raise ValueError("the run's bundle is too large")
                writing.write(chunk)
    return True


def run_area(root: str, run_id: uuid.UUID) -> Path:
    """``run_id``'s area of the worktree volume, as the worker and its unit see it."""
    return Path(root) / RUNS_DIR / str(run_id)


def repository_mirror(workspace_id: uuid.UUID, repository: str) -> Path:
    """The worker's mirror of ``repository`` (``owner/name``); ``ValueError`` if path-like."""
    owner, name = split_repo_name(repository)
    return mirrors_dir() / str(workspace_id) / owner / name


def positive_number(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name) or str(default)
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not 0 < value < float("inf"):
        raise ValueError(f"{name} must be a positive number, not {raw!r}")
    return value


def unit_env(
    root: str, run_id: uuid.UUID, env: Mapping[str, str], own: Mapping[str, str]
) -> dict[str, str]:
    """A unit's environment: ``env``, pointed into its run's area, and its executor's ``own``.

    ``ValueError`` naming any name not on the run process allow-list.
    """
    refused = sorted(set(env) - RUN_PROCESS_ALLOWED_ENV)
    if refused:  # names only: the values may be secrets
        raise ValueError(f"a run unit may not hold {', '.join(refused)}")
    area = run_area(root, run_id)
    own = {
        "SCF_SANDBOX_WORKTREE_ROOT": str(area),
        "SCF_REPO_MIRRORS_DIR": str(area / "mirrors"),
        RUN_BUNDLE_ENV: str(area / BUNDLE_NAME),
        **own,
    }
    # Under both prefixes: the worker's value under an old name would conflict with the unit's.
    dropped = IMAGE_ENV | scf_env.aliases(own)
    return {k: v for k, v in env.items() if k not in dropped} | {k: v for k, v in own.items() if v}


class RunAreas:
    """The area handling of an executor whose units mount the worktree volume."""

    _root: str  #: Where the worker mounts the volume.

    def _check_volume(self) -> None:
        if not self._root:
            raise ExecutorUnavailable(
                "SCF_SANDBOX_WORKTREE_ROOT is unset: a run unit mounts the worktree volume there"
            )
        if not mirrors_dir().is_relative_to(self._root):
            raise ExecutorUnavailable(
                f"SCF_REPO_MIRRORS_DIR is not under {self._root}: "
                "a run unit would not see the mirrors"
            )

    def _stage(self, run_id: uuid.UUID, workspace_id: uuid.UUID, repository: str | None) -> None:
        """A fresh area for the run, holding a clone of its repository's mirror alone."""
        self.remove_area(run_id)  # one an earlier launch of the run left behind
        clones = run_area(self._root, run_id) / "mirrors"
        clones.mkdir(parents=True)
        if not repository:
            return
        mirror = repository_mirror(workspace_id, repository)
        target = clones / mirror.relative_to(mirrors_dir())
        # From inside the worker's own mirror: no repository is looked up elsewhere.
        _git("clone", "--bare", "--shared", "--quiet", str(mirror), str(target), cwd=mirror)

    def collect(
        self,
        run_id: uuid.UUID,
        repo_path: str | None,
        branch: str | None,
        head: str | None = None,
    ) -> None:
        """Bring the run's ``branch`` into the worker's mirror ``repo_path``.

        From a private copy of the bundle the unit left, verified against the mirror,
        and fast-forward only. Without a bundle the run added no commit, and the
        branch is created at ``head`` only when the mirror already has that commit.
        Only a plain branch name; every git call names the mirror as its repository.
        """
        if not repo_path or not branch:
            return
        if _BRANCH.fullmatch(branch) is None or ".." in branch or branch.endswith((".lock", "/")):
            raise ValueError(f"refusing to fetch the run branch {branch!r}")
        mirror = f"--git-dir={repo_path}"
        ref = f"refs/heads/{branch}"
        area = run_area(self._root, run_id)
        with tempfile.TemporaryDirectory(prefix="scf-run-bundle-") as private:
            bundle = Path(private) / BUNDLE_NAME
            if _copy_bundle(area / BUNDLE_NAME, bundle):
                _git(mirror, "bundle", "verify", "--quiet", str(bundle))
                _git(mirror, "fetch", "--no-tags", "--quiet", str(bundle), f"{ref}:{ref}")
                return
        if not head or _COMMIT.fullmatch(head) is None:
            return
        _git(mirror, "rev-parse", "--quiet", "--verify", f"{head}^{{commit}}")
        try:
            current = _git(mirror, "rev-parse", "--quiet", "--verify", ref)
        except subprocess.CalledProcessError:  # no such branch yet
            current = ""
        if current and current != head:
            raise ValueError(f"the mirror's {branch} is not the run's head")
        if not current:
            _git(mirror, "update-ref", ref, head, "")  # only while it still does not exist

    def remove_area(self, run_id: uuid.UUID) -> None:
        """Delete ``run_id``'s area of the worktree volume, if there is one."""
        shutil.rmtree(run_area(self._root, run_id), ignore_errors=True)

    def run_areas(self) -> dict[uuid.UUID, float]:
        """Each run's area on the volume, with when it last changed (a timestamp)."""
        areas: dict[uuid.UUID, float] = {}
        with contextlib.suppress(FileNotFoundError):
            for entry in (Path(self._root) / RUNS_DIR).iterdir():
                with contextlib.suppress(ValueError):
                    run_id = uuid.UUID(entry.name)
                    if str(run_id) == entry.name and entry.is_dir() and not entry.is_symlink():
                        areas[run_id] = entry.stat().st_mtime
        return areas
