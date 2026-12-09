"""A run's branch exported from the worker's mirror as a git bundle (#638)."""

from __future__ import annotations

import base64
import subprocess
import uuid
from pathlib import Path

import pytest

from scf_worker.run_export import export_branch, export_branch_task

WS = uuid.uuid4()
BRANCH = "forge/run-1"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str, str]:
    """A bare mirror of acme/widgets with a run branch one commit ahead of main."""
    monkeypatch.setenv("FORGE_REPO_MIRRORS_DIR", str(tmp_path / "mirrors"))
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "a.txt").write_text("a\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "base")
    base = _git(work, "rev-parse", "HEAD")
    _git(work, "checkout", "-q", "-b", BRANCH)
    (work / "b.txt").write_text("b\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "run")
    head = _git(work, "rev-parse", "HEAD")
    bare = tmp_path / "mirrors" / str(WS) / "acme" / "widgets"
    bare.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    return work, base, head


def test_the_bundle_carries_the_run_branch_into_a_clone_with_the_base(
    mirror: tuple[Path, str, str], tmp_path: Path
) -> None:
    work, base, head = mirror
    answer = export_branch(str(WS), "acme/widgets", BRANCH, head, base)

    bundle = tmp_path / "run.bundle"
    bundle.write_bytes(base64.b64decode(answer["bundle"]))
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "-b", "main", "--single-branch", str(work), str(clone))
    _git(clone, "fetch", "-q", str(bundle), f"{BRANCH}:{BRANCH}")
    assert _git(clone, "rev-parse", BRANCH) == head
    # Only the run's commit travels: the base is the bundle's one prerequisite.
    verified = subprocess.run(
        ["git", "bundle", "verify", str(bundle)], cwd=clone, capture_output=True, text=True
    )
    assert "requires this ref" in verified.stdout + verified.stderr
    assert base in verified.stdout + verified.stderr


@pytest.mark.parametrize(
    ("repo", "branch", "head", "error"),
    [
        ("acme/other", BRANCH, None, "no mirror of acme/other"),
        ("acme/widgets", "forge/run-gone", None, "no branch forge/run-gone"),
        ("acme/widgets", BRANCH, "f" * 40, "has moved on"),
        ("../x", BRANCH, None, "owner/name"),
    ],
)
def test_a_branch_that_cannot_be_exported_says_why(
    mirror: tuple[Path, str, str], repo: str, branch: str, head: str | None, error: str
) -> None:
    _, base, run_head = mirror
    answer = export_branch(str(WS), repo, branch, head or run_head, base)
    assert "bundle" not in answer
    assert error in answer["error"]


def test_another_workspaces_mirror_is_never_read(mirror: tuple[Path, str, str]) -> None:
    _, base, head = mirror
    answer = export_branch(str(uuid.uuid4()), "acme/widgets", BRANCH, head, base)
    assert "no mirror" in answer["error"]


def test_the_worker_log_never_shows_the_bundle() -> None:
    """Celery logs each return value: only the key may show, never the code."""
    from celery.utils.saferepr import saferepr

    shown = saferepr(
        {"bundle": "IyB2MiBnaXQgYnVuZGxl" * 100}, export_branch_task.resultrepr_maxsize
    )
    assert "IyB2" not in shown
