"""Git-worktree sandbox and ``AGENTS.md`` loader (V1 isolation).

V1 isolation uses git worktrees (spec: "Sandbox (V1) | Git worktrees"). A
:class:`WorktreeSandbox` creates a throwaway worktree+branch off a base ref and
removes it on cleanup, giving an agent an isolated checkout with no cross-task
filesystem access. All git operations are local (no network).

This module is unchanged from F06 except that :class:`SandboxError` now lives in
``scf_agent.sandbox.base`` so the worktree and container error families share a
single root; the public ``scf_agent.sandbox.SandboxError`` name is preserved.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterable
from pathlib import Path
from types import TracebackType

from scf_agent.sandbox.base import SandboxError
from scf_contracts.legacy_names import BRANCH_PREFIX
from scf_policy.static_gate import StaticGateResult
from scf_policy.verification import run_static_gate

__all__ = [
    "AGENTS_MD_MAX_BYTES",
    "INSTRUCTION_FILENAMES",
    "SandboxError",
    "WorktreeSandbox",
    "checkout_git",
    "discover_agents_md",
    "load_agents_md",
    "own_repository",
    "stage_all",
    "worktree_git_dir",
]

#: Candidate AGENTS.md filenames, in priority order.
_AGENTS_FILENAMES = ("AGENTS.md", "agents.md", "AGENTS.MD")

#: Read in place of a missing root ``AGENTS.md``: the first that exists (#640). A name
#: added here belongs in the worker's ``diff_gates._INSTRUCTION_FILES`` too.
_FALLBACK_FILENAMES = (
    "CLAUDE.md",
    ".github/copilot-instructions.md",
    "CONTRIBUTING.md",
    ".github/CONTRIBUTING.md",
    "docs/CONTRIBUTING.md",
)

#: Where a repository's root instructions are looked for, in priority order.
INSTRUCTION_FILENAMES = ("AGENTS.md", *_FALLBACK_FILENAMES)

#: Directories never descended when discovering nested AGENTS.md files.
_SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".next",
        "dist",
        "build",
        ".mypy_cache",
    }
)


def _agents_md_in(directory: Path) -> Path | None:
    """Return the AGENTS.md file directly in ``directory`` (first name wins)."""
    for name in _AGENTS_FILENAMES:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def discover_agents_md(repo_root: str | Path, *, subpath: str | Path | None = None) -> list[Path]:
    """Discover AGENTS.md files to merge, ordered root-first then by depth/name.

    Without ``subpath`` every AGENTS.md in the tree is returned (root plus each
    nested one). With ``subpath`` only the files on the root→subpath ancestry are
    returned (the hierarchical scope an agent working in that subdir sees), so a
    deep worktree merges its own directory chain, not the whole repo.
    """
    root = Path(repo_root)
    if subpath is not None:
        found: list[Path] = []
        current = root
        candidate = _agents_md_in(current)
        if candidate is not None:
            found.append(candidate)
        for part in Path(subpath).parts:
            current = current / part
            if not current.is_dir():
                break
            nested = _agents_md_in(current)
            if nested is not None:
                found.append(nested)
        return found

    root_file = _agents_md_in(root)
    nested_files: list[Path] = []
    for dirpath, dirnames, _filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        directory = Path(dirpath)
        if directory == root:
            continue
        nested = _agents_md_in(directory)
        if nested is not None:
            nested_files.append(nested)
    nested_files.sort(key=lambda p: (len(p.relative_to(root).parts), p.as_posix()))
    return ([root_file] if root_file is not None else []) + nested_files


#: Total size cap on the merged AGENTS.md text that enters a system prompt (#516).
AGENTS_MD_MAX_BYTES = 32 * 1024


def load_agents_md(
    repo_root: str | Path,
    *,
    subpaths: Iterable[str | Path] | None = None,
    max_bytes: int = AGENTS_MD_MAX_BYTES,
) -> str | None:
    """Return the merged ``AGENTS.md`` narrative for ``repo_root``, or ``None``.

    Spec: ``AGENTS.md`` is "narrative instructions loaded into agent context at
    run time". A repo may place additional ``AGENTS.md`` files in subdirectories
    to add path-scoped instructions; this loader merges them (root first) under
    per-file headers. A lone root file is returned verbatim (no header) so the
    single-file case is byte-for-byte unchanged.

    Without a root ``AGENTS.md``, the first of ``_FALLBACK_FILENAMES`` the
    repository has stands in for it, under a header naming it (#640).

    With ``subpaths`` only the root file and the files on each root→subpath
    chain are merged (an empty list means the root file alone); without it,
    every file in the tree. The result is capped at ``max_bytes``: files past
    the cap are left out and a closing note names them.
    """
    root = Path(repo_root)
    if subpaths is None:
        files = discover_agents_md(root)
    else:
        # Repo-relative paths only: an absolute path or ``..`` would leave the repo.
        safe = [p for p in subpaths if not Path(p).is_absolute() and ".." not in Path(p).parts]
        chains = [discover_agents_md(root, subpath=p) for p in ["", *safe]]
        files = sorted(
            {f for chain in chains for f in chain},
            key=lambda f: (len(f.relative_to(root).parts), f.as_posix()),
        )
    if _agents_md_in(root) is None:
        files = [*[root / n for n in _FALLBACK_FILENAMES if (root / n).is_file()][:1], *files]
    base = root.resolve()
    files = [f for f in files if f.resolve().is_relative_to(base)]
    if not files:
        return None
    texts = [f.read_text(errors="replace") for f in files]
    if len(files) == 1 and files[0] == _agents_md_in(root):
        sections = texts
    else:
        sections = [
            f"# {f.name} ({f.relative_to(root).as_posix()})\n{text.strip()}"
            for f, text in zip(files, texts, strict=True)
        ]

    kept: list[str] = []
    used = 0
    for section in sections:
        used += len(section.encode()) + 2
        if used > max_bytes:
            break
        kept.append(section)
    if len(kept) == len(sections):
        return "\n\n".join(kept)
    cut = [f.relative_to(root).as_posix() for f in files[len(kept) :]]
    if not kept:  # the first file alone is over the cap: keep its head
        kept = [sections[0].encode()[:max_bytes].decode(errors="ignore")]
    note = (
        f"[AGENTS.md content over the {max_bytes}-byte cap was left out: "
        f"{', '.join(cut)}. Read those files directly if they apply to your work.]"
    )
    return "\n\n".join([*kept, note])


#: Set on every git call on a run checkout: no hooks, no file-system monitor, and no
#: ``git status`` run inside a nested repository. ``-c`` settings reach nested git calls.
_CHECKOUT_CONFIG = (
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "diff.ignoreSubmodules=all",
)  # fmt: skip


def checkout_git(worktree: Path, git_dir: Path) -> list[str]:
    """The ``git`` argv for a call on the checkout ``worktree`` of the repository ``git_dir``.

    A sandbox can write the checkout, its ``.git`` file included, so the repository is
    named here and never found from the checkout.
    """
    return [
        "git",
        "-C",
        str(worktree),
        f"--git-dir={git_dir}",
        f"--work-tree={worktree}",
        *_CHECKOUT_CONFIG,
    ]


def worktree_git_dir(repo: Path, worktree: Path) -> Path:
    """The directory ``repo`` keeps for its linked ``worktree``, read from ``repo``'s side."""
    common = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout
    target = worktree.resolve()
    for admin in (Path(common.strip()) / "worktrees").glob("*"):
        gitfile = admin / "gitdir"
        if gitfile.is_file() and Path(gitfile.read_text().strip()).parent.resolve() == target:
            return admin
    raise SandboxError(f"{worktree} is not a worktree of {repo}")


def stage_all(worktree: Path, git_dir: Path) -> None:
    """``git add -A`` on the checkout, leaving submodules as they are.

    git checks a changed submodule by running git inside it, in a repository the
    checkout holds, so those paths are left out.
    """
    git = checkout_git(worktree, git_dir)
    index = subprocess.run([*git, "ls-files", "-s", "-z"], check=True, capture_output=True)  # nosec B603  # git with an argv list; no shell
    gitlinks = [
        entry.split(b"\t", 1)[1].decode()
        for entry in index.stdout.split(b"\0")
        if entry.startswith(b"160000 ")
    ]
    excluded = [f":(exclude,literal){path}" for path in gitlinks]
    subprocess.run([*git, "add", "-A", "--", ".", *excluded], check=True, capture_output=True)  # nosec B603  # git with an argv list; no shell


#: The size and time of a file say whether it changed: the index is the worker's, and the
#: sandbox sees another owner, and another inode when the volume is mounted elsewhere.
_OWN_CONFIG = """\
[core]
\trepositoryformatversion = 0
\tfilemode = true
\tbare = false
\tlogallrefupdates = true
\tcheckStat = minimal
"""


def own_repository(worktree: Path, git_dir: Path, base: str | None = None) -> None:
    """Give the checkout ``worktree`` a repository of its own, for the commands of its sandbox.

    git makes a worktree's ``.git`` a file that names the mirror, which no sandbox may see.
    This puts a directory there instead, holding the checked-out commit, ``base`` and the
    history between them (shallow below it), and the index. It has no remote and no setting
    or branch of the mirror but ``base``. ``git_dir`` stays the checkout's repository for the
    worker, which never reads this one: a sandbox can write anything in it (#1069).
    """

    def git(*args: str, stdin: str | None = None, env: dict[str, str] | None = None) -> str:
        return _git(worktree, *args, git_dir=git_dir, stdin=stdin, env=env).stdout.strip()

    head = git("rev-parse", "HEAD")
    tip, branch = head, ""
    if base:
        with contextlib.suppress(SandboxError):  # its branch may be gone since the run started
            tip = git("rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
            other, _, name = git("rev-parse", "--symbolic-full-name", base).partition("refs/heads/")
            branch = "" if other else name
    listed = git("rev-list", "--boundary", f"{tip}...{head}").splitlines()
    shallow = [line[1:] for line in listed if line.startswith("-")] or [head]

    made = Path(tempfile.mkdtemp(prefix="scf-git-", dir=worktree.parent))
    try:
        for name in ("hooks", "info", "objects/pack", "refs/heads", "refs/tags"):
            (made / name).mkdir(parents=True)
        # git writes a pack in the object directory first and then renames it, so that is the
        # new one: the mirror's may be read-only, or on another volume.
        objects = git("rev-parse", "--path-format=absolute", "--git-path", "objects")
        env = {
            "GIT_OBJECT_DIRECTORY": str(made / "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects,
        }
        # No delta is searched for: what the mirror has packed is copied as it is.
        git(
            "pack-objects", "--quiet", "--revs", "--shallow", "--window=0", "--delta-base-offset",
            str(made / "objects" / "pack" / "pack"),
            stdin="".join(f"--shallow {commit}\n" for commit in shallow) + f"{head}\n{tip}\n",
            env=env,
        )  # fmt: skip
        (made / "shallow").write_text("".join(f"{commit}\n" for commit in shallow))
        (made / "config").write_text(_OWN_CONFIG)
        (made / "HEAD").write_text(f"{head}\n")
        if branch:
            names = (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}")
            (made / "packed-refs").write_text("".join(f"{tip} {name}\n" for name in names))
        # With its time: git compares it with the files' to know which to read again.
        shutil.copy2(git_dir / "index", made / "index")

        # An earlier sandbox of the same checkout may have left anything here.
        old = worktree / ".git"
        if old.is_dir() and not old.is_symlink():
            shutil.rmtree(old)
        else:
            old.unlink(missing_ok=True)
        made.rename(old)
    except OSError as exc:
        raise SandboxError(f"the checkout's own repository could not be made: {exc}") from exc
    finally:
        shutil.rmtree(made, ignore_errors=True)


def _git(
    repo_root: Path,
    *args: str,
    git_dir: Path | None = None,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """``git`` in ``repo_root``; ``git_dir`` names its repository when it is a run checkout."""
    argv = (
        checkout_git(repo_root, git_dir)
        if git_dir
        else ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo_root)]
    )
    try:
        return subprocess.run(
            [*argv, *args],
            check=True,
            capture_output=True,
            text=True,
            input=stdin,
            env={**os.environ, **env} if env else None,
        )
    except FileNotFoundError as exc:  # git binary missing
        raise SandboxError("git executable not found") from exc
    except subprocess.CalledProcessError as exc:
        raise SandboxError(f"git {' '.join(args)} failed: {exc.stderr.strip()}") from exc


class WorktreeSandbox:
    """An isolated git worktree for a single agent run.

    Usage::

        with WorktreeSandbox(repo, base_branch="main") as worktree:
            ...  # work inside `worktree`
        # worktree is removed here

    Or imperatively via :meth:`create` / :meth:`cleanup`.
    """

    def __init__(
        self,
        repo_root: str | Path,
        *,
        base_branch: str = "main",
        branch_prefix: str = BRANCH_PREFIX,
        root: str | Path | None = None,
    ) -> None:
        self.repo_root = Path(repo_root)
        #: The directory the per-run holder is made in; ``None`` is the system temp directory.
        self.root = root
        self.base_branch = base_branch
        self.branch_prefix = branch_prefix
        self._holder: Path | None = None
        self.worktree_path: Path | None = None
        #: The checkout's repository, recorded when it is made: every later git call names it.
        self.git_dir: Path | None = None
        self.branch: str | None = None

    def create(self, branch: str | None = None, *, reset: bool = False) -> Path:
        """Create the worktree+branch and return its path.

        ``reset`` puts an existing ``branch`` back at the base instead of refusing it:
        a revision works on its pull request's branch from the pushed head (#387).
        """
        if self.worktree_path is not None:
            raise SandboxError("sandbox already created")
        self.branch = branch or f"{self.branch_prefix}/{uuid.uuid4().hex[:8]}"
        self._holder = Path(tempfile.mkdtemp(prefix="scf-wt-", dir=self.root))
        target = self._holder / "tree"
        try:
            _git(
                self.repo_root,
                "worktree",
                "add",
                "-B" if reset else "-b",
                self.branch,
                str(target),
                self.base_branch,
            )
            self.git_dir = worktree_git_dir(self.repo_root, target)
        except SandboxError:
            self.cleanup()  # no empty holder left behind (#533)
            raise
        self.worktree_path = target
        return target

    def _changed_files(self) -> list[str]:
        """Repo-relative paths this run changed vs base (tracked diff + untracked)."""
        tree = self.worktree_path
        assert tree is not None  # guarded by callers
        git_dir = self.git_dir
        tracked = _git(
            tree, "diff", "--name-only", self.base_branch, git_dir=git_dir
        ).stdout.splitlines()
        untracked = _git(
            tree, "ls-files", "--others", "--exclude-standard", git_dir=git_dir
        ).stdout.splitlines()
        seen = dict.fromkeys(p for p in (*tracked, *untracked) if p.strip())
        return list(seen)

    def verify_forbidden_shortcuts(self, forbidden_shortcuts: list[str]) -> StaticGateResult:
        """Static forbidden-shortcuts verification over this run's change set.

        A real verification check (not just a prompt directive): scans the files
        the run actually produced in this worktree and returns a *failing*
        :class:`StaticGateResult` when any forbidden shortcut is present, so the
        verification step can gate the run rather than merely asking the agent to
        avoid the shortcut. Only changed/added files are scanned, keeping the gate
        scoped to the run's own output.
        """
        if self.worktree_path is None:
            raise SandboxError("sandbox not created")
        return run_static_gate(self.worktree_path, forbidden_shortcuts, paths=self._changed_files())

    def cleanup(self) -> None:
        """Remove the worktree and its temp holder. Safe to call repeatedly."""
        if self.worktree_path is not None:
            # On failure, fall back to filesystem removal of the holder below.
            with contextlib.suppress(SandboxError):
                _git(self.repo_root, "worktree", "remove", "--force", str(self.worktree_path))
            self.worktree_path = None
        if self._holder is not None:
            shutil.rmtree(self._holder, ignore_errors=True)
            self._holder = None
        # Drop any now-stale worktree administrative entries.
        with contextlib.suppress(SandboxError):
            _git(self.repo_root, "worktree", "prune")

    def __enter__(self) -> Path:
        return self.create()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.cleanup()
