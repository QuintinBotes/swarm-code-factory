"""A checkout's own repository, which its sandbox's commands use (#1069)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from scf_agent.sandbox import WorktreeSandbox, own_repository

#: No setting of the machine: what git does here comes from the checkout alone.
_ENV = {"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        env=_ENV,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(f"{name}\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


class _Origin:
    """``main`` moved on after ``work`` left it; another run's branch and a remote exist too."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        _git(path, "init", "-q", "-b", "main")
        self.old = _commit(path, "old.txt")
        self.fork = _commit(path, "fork.txt")
        _git(path, "checkout", "-q", "-b", "scf/run-other")
        self.other = _commit(path, "other.txt")
        _git(path, "checkout", "-q", "-b", "work", self.fork)
        self.first = _commit(path, "first.txt")
        self.head = _commit(path, "second.txt")
        _git(path, "checkout", "-q", "main")
        self.base = _commit(path, "landed.txt")
        _git(path, "remote", "add", "origin", "https://example.test/credential.git")
        _git(path, "config", "http.extraHeader", "Authorization: credential")


@pytest.fixture
def origin(tmp_path: Path) -> _Origin:
    return _Origin(tmp_path / "origin")


@pytest.fixture
def box(origin: _Origin, tmp_path: Path):
    box = WorktreeSandbox(origin.path, base_branch="work", root=tmp_path)
    box.create(branch="scf/run-this")
    yield box
    box.cleanup()


def _own(box: WorktreeSandbox, base: str | None = "main") -> Path:
    assert box.worktree_path is not None and box.git_dir is not None
    own_repository(box.worktree_path, box.git_dir, base)
    return box.worktree_path


def _objects(tree: Path) -> set[str]:
    listed = _git(tree, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
    return set(listed.split())


def test_git_works_without_the_mirror(origin: _Origin, box: WorktreeSandbox) -> None:
    tree = _own(box)
    origin.path.rename(origin.path.with_name("away"))

    assert _git(tree, "rev-parse", "HEAD") == origin.head
    assert _git(tree, "status", "--porcelain") == ""
    assert _git(tree, "ls-files").split() == ["first.txt", "fork.txt", "old.txt", "second.txt"]
    for base in ("main", "origin/main", origin.base):
        changed = _git(tree, "diff", "--name-only", f"{base}...").split()
        assert changed == ["first.txt", "second.txt"]
        assert "landed.txt" in _git(tree, "diff", "--name-only", base)
    assert _git(tree, "log", "--format=%H").split() == [origin.head, origin.first, origin.fork]
    assert _git(tree, "show", "HEAD:old.txt") == "old.txt"
    _git(tree, "fsck", "--strict")
    _git(tree, "clone", "-q", ".", str(box.worktree_path.parent / "clone"))  # type: ignore[union-attr]

    (tree / "old.txt").write_text("changed\n")
    assert _git(tree, "status", "--porcelain") == "M old.txt"

    origin.path.with_name("away").rename(origin.path)


def test_it_holds_the_commit_and_its_base_and_nothing_else_of_the_mirror(
    origin: _Origin, box: WorktreeSandbox
) -> None:
    tree = _own(box)

    refs = _git(tree, "for-each-ref", "--format=%(refname) %(objectname)").splitlines()
    assert refs == [f"refs/heads/main {origin.base}", f"refs/remotes/origin/main {origin.base}"]
    objects = _objects(tree)
    assert {origin.head, origin.first, origin.fork, origin.base} <= objects
    assert not {origin.other, origin.old} & objects
    assert not (tree / ".git" / "objects" / "info" / "alternates").exists()
    for file in (tree / ".git").rglob("*"):
        if file.is_file():
            content = file.read_bytes()
            assert b"credential" not in content and str(origin.path).encode() not in content, file


@pytest.mark.parametrize("base", [None, "work", "gone"])
def test_without_another_base_it_holds_the_one_commit(
    origin: _Origin, box: WorktreeSandbox, base: str | None
) -> None:
    tree = _own(box, base)
    assert _git(tree, "log", "--format=%H") == origin.head
    assert _git(tree, "status", "--porcelain") == ""
    assert origin.first not in _objects(tree)


def test_a_merge_of_the_base_keeps_its_history_short(origin: _Origin, box: WorktreeSandbox) -> None:
    assert box.worktree_path is not None
    _git(box.worktree_path, "merge", "-q", "--no-edit", "main")
    tree = _own(box)
    assert set(_git(tree, "log", "--format=%H", "HEAD^@").split()) == {
        origin.head,
        origin.first,
        origin.fork,
        origin.base,
    }
    assert _git(tree, "diff", "--name-only", "main").split() == ["first.txt", "second.txt"]
    _git(tree, "fsck")


@pytest.mark.parametrize("left", ["repository", "file", "link", "nothing"])
def test_it_replaces_what_an_earlier_sandbox_left(
    origin: _Origin, box: WorktreeSandbox, tmp_path: Path, left: str
) -> None:
    """A line's stations share a checkout: the next one's repository is made afresh, from the
    worker's side alone, and nothing the ``.git`` it finds names is read or written."""
    marker, elsewhere = tmp_path / "marker", tmp_path / "elsewhere"
    tree = _own(box)
    dot_git = tree / ".git"
    (dot_git / "config").write_text(
        f'[core]\n\tfsmonitor = "touch {marker}; false"\n\thooksPath = hooks\n'
        f'[filter "marked"]\n\tclean = "touch {marker}; cat"\n'
    )
    (dot_git / "objects" / "info").mkdir()
    (dot_git / "objects" / "info" / "alternates").write_text(f"{origin.path}/.git/objects\n")
    (dot_git / "HEAD").write_text("ref: refs/heads/main\n")
    if left != "repository":
        dot_git.rename(elsewhere)
    if left == "file":
        dot_git.write_text(f"gitdir: {elsewhere}\n")
    if left == "link":
        dot_git.symlink_to(elsewhere)
    before = {p: p.read_bytes() for p in elsewhere.rglob("*") if p.is_file()}

    _own(box)

    assert dot_git.is_dir() and not dot_git.is_symlink()
    assert _git(tree, "rev-parse", "HEAD") == origin.head
    assert _git(tree, "status", "--porcelain") == ""
    assert not (dot_git / "objects" / "info" / "alternates").exists()
    assert not marker.exists()
    assert {p: p.read_bytes() for p in elsewhere.rglob("*") if p.is_file()} == before
    assert [p.name for p in tree.parent.iterdir()] == ["tree"]


def test_nothing_is_written_to_the_mirror(origin: _Origin, box: WorktreeSandbox) -> None:
    """It may be read-only, or on another volume, from which git can't rename a pack."""
    folders = [p for p in (origin.path / ".git" / "objects").rglob("*") if p.is_dir()]
    try:
        for folder in folders:
            folder.chmod(0o555)
        tree = _own(box)
    finally:
        for folder in folders:
            folder.chmod(0o755)
    assert _git(tree, "log", "--format=%s", "main..HEAD").splitlines()
    _git(tree, "fsck", "--no-dangling")
