"""A setup starts from the packages an earlier run's setup downloaded (#693)."""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from scf_agent.sandbox.settings import SandboxSettings
from scf_contracts import (
    AgentObjective,
    CommandOutput,
    Policy,
    RepoTarget,
    SandboxKind,
    SandboxSpec,
)
from scf_worker import run_workspace
from scf_worker.deps_cache import KEPT, DepsCache
from scf_worker.run_workspace import prepared_workspace, run_declared_checks

POLICY = """\
repo_id: sample
setup: {command: install, registries: [npm]}
commands: {test: run-tests}
"""
OURS = uuid.uuid4()


def _git(repo: Path, *args: str) -> str:
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo)]
    return subprocess.run([*git, *args], check=True, capture_output=True, text=True).stdout.strip()


class _Stack:
    """A repository, and sandboxes whose ``install`` downloads what ``/deps`` lacks."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "worktrees"
        self.root.mkdir()
        self.settings = SandboxSettings(kind=SandboxKind.CONTAINER, worktree_root=str(self.root))
        self.downloads = 0
        self.repo = tmp_path / "sample"
        (self.repo / ".scf").mkdir(parents=True)
        (self.repo / ".scf" / "policy.yaml").write_text(POLICY)
        _git(self.repo, "init", "-q", "-b", "main")
        self.commit("pnpm-lock.yaml", "v1")

    def commit(self, name: str, text: str) -> str:
        (self.repo / name).write_text(text)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", name)
        return _git(self.repo, "rev-parse", "HEAD")

    async def preflight(self) -> None:
        pass

    async def create(self, spec: SandboxSpec) -> Any:
        package = self.root / spec.deps_subpath / "npm" / "package.tgz"

        async def run(command: str, *, cwd: str, timeout_s: int) -> CommandOutput:
            if command == "install" and not package.exists():
                package.parent.mkdir()
                package.write_text("the package")
                self.downloads += 1
            if command == "run-tests":  # a sandbox may write to its own caches
                package.write_text("changed")
            return CommandOutput(
                exit_code=0, stdout=package.read_text() if package.exists() else ""
            )

        async def teardown(*, reason: str) -> None:
            pass

        return SimpleNamespace(run=run, teardown=teardown, workspace_dir="/workspace", removed=True)

    def run(self, base: str = "main", **context: Any) -> int:
        """Start an agent's run from ``base``: how often its setup downloaded the package."""
        before = self.downloads
        objective = AgentObjective(
            objective="x",
            context={"repo_path": str(self.repo), **context},
            repo_targets=[RepoTarget(repo="acme/sample", base_branch=base)],
        )
        with prepared_workspace(
            objective, run_id=uuid.uuid4(), workspace_id=OURS, settings=self.settings
        ):
            return self.downloads - before

    def checks(self, commit: str = "main", workspace_id: uuid.UUID = OURS) -> tuple[int, str]:
        """Check ``commit``: how often its setup downloaded, and the output it recorded."""
        before = self.downloads
        setup, _ = run_declared_checks(
            self.repo,
            commit,
            Policy.model_validate(yaml.safe_load(POLICY)),
            run_id=uuid.uuid4(),
            workspace_id=workspace_id,
            settings=self.settings,
        )
        return self.downloads - before, setup.output_tail


@pytest.fixture
def stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Stack:
    stack = _Stack(tmp_path)
    monkeypatch.setattr(run_workspace, "build_sandbox_provider", lambda settings: stack)
    return stack


def test_a_later_setup_starts_from_the_packages_of_a_runs_first(stack: _Stack) -> None:
    base = _git(stack.repo, "rev-parse", "HEAD")
    assert stack.run() == 1
    head = stack.commit("change.txt", "x")

    # Twice: what the first checks wrote to their packages did not reach the second.
    for _ in range(2):
        assert stack.checks(head) == (0, f"Package caches from {base}\nthe package")
    assert stack.run() == 0
    assert [path.name for path in stack.root.iterdir()] == ["deps-cache"]


def test_an_entry_is_for_one_workspace_and_one_set_of_lockfiles(stack: _Stack) -> None:
    stack.run()
    assert stack.checks(workspace_id=uuid.uuid4()) == (1, "the package")
    assert stack.checks(stack.commit("pnpm-lock.yaml", "v2")) == (1, "the package")


def test_a_branchs_packages_stay_on_that_branch(stack: _Stack) -> None:
    _git(stack.repo, "checkout", "-q", "-b", "unreviewed")
    head = stack.commit("change.txt", "x")
    assert stack.run("unreviewed") == 1

    assert stack.checks("main") == (1, "the package")
    assert stack.checks("unreviewed") == (0, f"Package caches from {head}\nthe package")


def test_only_a_new_runs_setup_keeps_its_packages(stack: _Stack) -> None:
    stack.checks()
    _git(stack.repo, "branch", "agent")
    revision = {"branch": "agent", "head": _git(stack.repo, "rev-parse", "agent")}
    assert stack.run(**{run_workspace.REVISION_BRANCH_KEY: revision}) == 1
    assert stack.run() == 1
    assert stack.run() == 0


def test_a_stations_cache_is_found_from_the_mirror(
    stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stations of a line share a checkout; its ``.git`` does not matter to the cache."""
    monkeypatch.setenv("SCF_SANDBOX_WORKTREE_ROOT", str(stack.root))
    stack.run()
    line = {"workflow_run_id": str(uuid.uuid4()), run_workspace.STATION_KEY: {"tools": []}}
    assert stack.run(**line) == 0
    [tree] = stack.root.glob("scf-wt-*/tree")
    shutil.rmtree(tree / ".git")
    (tree / ".git").write_text("gitdir: elsewhere\n")
    assert stack.run(**line) == 0


def test_a_repository_without_a_lockfile_has_no_cache(stack: _Stack) -> None:
    _git(stack.repo, "rm", "-q", "pnpm-lock.yaml")
    _git(stack.repo, "commit", "-q", "-m", "no lockfile")
    assert (stack.run(), stack.run()) == (1, 1)


def test_the_last_entries_used_stay(stack: _Stack) -> None:
    policy = Policy.model_validate(yaml.safe_load(POLICY))
    assert policy.setup is not None
    deps = stack.root / "made"
    deps.mkdir()
    entries: list[Path] = []
    for n in range(KEPT + 1):
        stack.commit("pnpm-lock.yaml", f"v{n}")
        cache = DepsCache.of(
            stack.repo / ".git",
            policy.setup,
            root=str(stack.root),
            workspace_id=OURS,
            image="node:1",
        )
        assert cache is not None
        cache.save(deps)
        entries.append(cache.folder / f"{cache.lock}-{cache.commit}")
        os.utime(entries[-1], (n, n))
    assert [entry.exists() for entry in entries] == [False] + [True] * KEPT
