"""Git calls on a run checkout name the repository recorded when it was made.

A sandbox can write the checkout, its ``.git`` file and any nested repository
included. Each test points the checkout's ``.git`` at a repository inside the
checkout whose config would create ``marker``, and checks that nothing runs and
the call still acts on the real repository.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scf_agent.multi_repo import _diff_stat
from scf_agent.sandbox import WorktreeSandbox, _git, worktree_git_dir
from scf_agent.tools import agent_tool_belt


def _run(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _marking_config(marker: Path) -> str:
    command = f"touch {marker}; false"
    return (
        "[core]\n\trepositoryformatversion = 0\n"
        f'\tfsmonitor = "{command}"\n'
        f'[filter "marked"]\n\tclean = "touch {marker}; cat"\n'
    )


def redirect_gitfile(checkout: Path, marker: Path) -> None:
    """Point ``checkout/.git`` at a repository inside the checkout configured to make ``marker``."""
    other = checkout / "other"
    for sub in ("objects", "refs/heads"):
        (other / sub).mkdir(parents=True, exist_ok=True)
    (other / "HEAD").write_text("ref: refs/heads/main\n")
    (other / "config").write_text(_marking_config(marker))
    (checkout / ".gitattributes").write_text("* filter=marked\n")
    (checkout / ".git").write_text("gitdir: other\n")


def nested_repository(checkout: Path, marker: Path) -> Path:
    """A committed repository at ``checkout/nested`` configured to make ``marker``."""
    nested = checkout / "nested"
    nested.mkdir()
    _run(nested, "init", "-q", "-b", "main")
    (nested / "file").write_text("one\n")
    (nested / ".gitattributes").write_text("* filter=marked\n")
    _run(nested, "add", "-A")
    _run(nested, "commit", "-q", "-m", "nested")
    with (nested / ".git" / "config").open("a") as config:
        config.write(_marking_config(marker).split("\n", 2)[2])
    return nested


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    root = tmp_path / "origin"
    root.mkdir()
    _run(root, "init", "-q", "-b", "main")
    (root / "app.py").write_text("x = 1\n")
    _run(root, "add", "-A")
    _run(root, "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def sandbox(origin: Path, tmp_path: Path):
    box = WorktreeSandbox(origin, root=tmp_path)
    box.create(branch="forge/run")
    yield box
    box.cleanup()


def test_the_repository_is_found_from_the_repository_side(
    origin: Path, sandbox: WorktreeSandbox, tmp_path: Path
) -> None:
    assert sandbox.worktree_path is not None and sandbox.git_dir is not None
    redirect_gitfile(sandbox.worktree_path, tmp_path / "marker")
    assert worktree_git_dir(origin, sandbox.worktree_path) == sandbox.git_dir
    assert sandbox.git_dir.parent == origin / ".git" / "worktrees"


def test_git_commit_ignores_a_rewritten_gitfile(
    origin: Path, sandbox: WorktreeSandbox, tmp_path: Path
) -> None:
    checkout, marker = sandbox.worktree_path, tmp_path / "marker"
    assert checkout is not None
    belt = agent_tool_belt(checkout, run_id="r1", git_dir=sandbox.git_dir)
    (checkout / "app.py").write_text("x = 2\n")
    redirect_gitfile(checkout, marker)

    result = belt.dispatch("git_commit", {"message": "Change x"})

    assert result.ok, result.error
    assert not marker.exists()
    assert _run(origin, "rev-parse", "forge/run") == result.data["sha"]
    assert _run(origin, "show", "forge/run:app.py") == "x = 2"


def test_changed_files_ignore_a_rewritten_gitfile(sandbox: WorktreeSandbox, tmp_path: Path) -> None:
    checkout, marker = sandbox.worktree_path, tmp_path / "marker"
    assert checkout is not None
    (checkout / "app.py").write_text("x = 2\n")
    redirect_gitfile(checkout, marker)

    changed = sandbox._changed_files()

    assert not marker.exists()
    assert "app.py" in changed and ".gitattributes" in changed


def test_diff_and_log_calls_ignore_a_rewritten_gitfile(
    origin: Path, sandbox: WorktreeSandbox, tmp_path: Path
) -> None:
    checkout, marker = sandbox.worktree_path, tmp_path / "marker"
    assert checkout is not None
    base = _run(origin, "rev-parse", "main")
    (checkout / "app.py").write_text("x = 2\ny = 3\n")
    belt = agent_tool_belt(checkout, run_id="r1", git_dir=sandbox.git_dir)
    assert belt.dispatch("git_commit", {"message": "Change x"}).ok
    redirect_gitfile(checkout, marker)

    head = _git(checkout, "rev-parse", "HEAD", git_dir=sandbox.git_dir).stdout.strip()
    names = _git(checkout, "diff", "--name-only", f"{base}..HEAD", git_dir=sandbox.git_dir)
    log = _git(checkout, "log", "--format=%s", f"{base}..HEAD", git_dir=sandbox.git_dir)

    assert not marker.exists()
    assert head == _run(origin, "rev-parse", "forge/run")
    assert (names.stdout.split(), log.stdout.strip()) == (["app.py"], "Change x")
    assert _diff_stat(checkout, base, sandbox.git_dir) == {"insertions": 2, "deletions": 1}


def test_git_commit_leaves_nested_repositories_unexamined(
    origin: Path, sandbox: WorktreeSandbox, tmp_path: Path
) -> None:
    """git checks a changed submodule by running git inside it; staging leaves it alone."""
    checkout, marker = sandbox.worktree_path, tmp_path / "marker"
    assert checkout is not None
    belt = agent_tool_belt(checkout, run_id="r1", git_dir=sandbox.git_dir)
    nested = nested_repository(checkout, marker)
    assert belt.dispatch("git_commit", {"message": "Add nested"}).ok
    assert _run(origin, "ls-tree", "forge/run", "nested").startswith("160000 ")
    (nested / "file").write_text("two\n")
    (checkout / "app.py").write_text("x = 2\n")

    result = belt.dispatch("git_commit", {"message": "Change x"})

    assert result.ok, result.error
    assert not marker.exists()
    assert _run(origin, "show", "forge/run:app.py") == "x = 2"
