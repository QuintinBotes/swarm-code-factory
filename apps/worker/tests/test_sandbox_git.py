"""git works in a run's sandboxes, and nothing written there counts for the worker (#1069).

The commands here are host processes (the ``worktree`` tier), so no daemon is needed;
``test_run_workspace_docker.py`` runs the same in a real container.
"""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest

from scf_agent.sandbox import WorktreeSandbox
from scf_agent.sandbox.settings import SandboxSettings
from scf_contracts import AgentObjective, CommandOutput, Policy, RepoTarget, SandboxKind
from scf_worker import run_workspace
from scf_worker.criterion_proof import PROVEN, prove_criteria
from scf_worker.held_out_check import run_scenario
from scf_worker.multi_repo_run import REPOSITORIES_KEY, prepared_repositories
from scf_worker.run_workspace import (
    prepared_workspace,
    remove_run_worktrees,
    run_branch,
    run_declared_checks,
    run_e2e_check,
)

#: Fails unless the checkout is a repository at the change's head with its base beside it.
GIT_WORKS = (
    'test -d .git && test "$(git log -1 --format=%s)" = change'
    ' && test -z "$(git status --porcelain)"'
    ' && test "$(git diff --name-only origin/main...)" = change.txt'
    " && git diff --quiet main HEAD -- a.txt && git ls-files --error-unmatch change.txt"
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _policy(**commands: str) -> Policy:
    return Policy.model_validate(
        {"repo_id": "sample", "languages": ["python"], "commands": commands}
    )


def _repository(tmp_path: Path, name: str = "sample", **commands: str) -> Path:
    """A bare mirror whose branch ``work`` adds ``change.txt`` to ``main``."""
    source = tmp_path / f"{name}-source"
    (source / ".scf").mkdir(parents=True)
    listed = "".join(f"  {key}: |\n    {command}\n" for key, command in commands.items())
    (source / ".scf" / "policy.yaml").write_text(
        f"repo_id: {name}\nlanguages: [python]\n" + (f"commands:\n{listed}" if listed else "")
    )
    (source / "a.txt").write_text("a\n")
    _git(source, "init", "-q", "-b", "main")
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "-m", "base")
    _git(source, "checkout", "-q", "-b", "work")
    (source / "change.txt").write_text("change\n")
    # The test of a criterion the change meets: it asks git which commit it is on.
    (source / "asks_git_test.sh").write_text('test "$(git log -1 --format=%s)" = change\n')
    _git(source, "add", "change.txt")
    _git(source, "commit", "-q", "-m", "change")
    mirror = tmp_path / name
    _git(tmp_path, "clone", "-q", "--bare", str(source), str(mirror))
    return mirror


@pytest.fixture(autouse=True)
def _worktree_tier(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "worktrees"
    root.mkdir()
    monkeypatch.setenv("SCF_SANDBOX_KIND", "worktree")
    monkeypatch.setenv("SCF_SANDBOX_WORKTREE_ROOT", str(root))
    return root


@pytest.fixture
def ids() -> dict[str, uuid.UUID]:
    return {"run_id": uuid.uuid4(), "workspace_id": uuid.uuid4()}


def _state(mirror: Path) -> tuple[str, bytes, list[str]]:
    hooks = sorted(p.name for p in (mirror / "hooks").iterdir())
    return _git(mirror, "for-each-ref"), (mirror / "config").read_bytes(), hooks


def test_every_check_runs_in_a_repository_at_its_commit(
    tmp_path: Path, ids: dict[str, uuid.UUID]
) -> None:
    mirror = _repository(tmp_path)

    [check] = run_declared_checks(mirror, "work", _policy(test=GIT_WORKS), base="main", **ids)
    assert check.passed, check.output_tail

    policy = Policy.model_validate(
        {"repo_id": "sample", "e2e": {"command": GIT_WORKS, "paths": ["*"]}}
    )
    e2e = run_e2e_check(mirror, "work", policy, base="main", **ids)
    assert e2e.passed, e2e.output_tail

    scenario = run_scenario(
        mirror, "work", files=[], command=GIT_WORKS, policy=None, base="main", **ids
    )
    assert scenario.passed


def test_a_criterions_test_sees_the_commit_it_runs_on(
    tmp_path: Path, ids: dict[str, uuid.UUID]
) -> None:
    mirror = _repository(tmp_path)
    source = tmp_path / "sample-source"
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "--amend", "--no-edit")
    _git(source, "push", "-q", "--force", str(mirror), "work")
    [proof] = prove_criteria(
        mirror,
        base="main",
        head="work",
        criteria=["one"],
        proof_map={"one": {"kind": "change", "tests": ["asks_git_test.sh"]}},
        policy=Policy.model_validate({"repo_id": "sample", "tests_command": "sh"}),
        passed_checks=(),
        **ids,
    )
    assert proof.verdict == PROVEN, proof


def _hostile(marker: Path) -> str:
    """What a check can write to its repository: a commit on every branch, then hooks,
    settings that name programs, another object store, an index and a rewritten ``HEAD``."""
    return (
        "git -c user.name=x -c user.email=x@x commit -q --allow-empty -m planted"
        " && git branch -f main HEAD && git branch scf/run-planted"
        " && mkdir -p .git/hooks .git/objects/info"
        " && for hook in pre-commit post-commit post-checkout post-index-change"
        " reference-transaction; do"
        f" printf '#!/bin/sh\\ntouch {marker}\\n' > .git/hooks/$hook;"
        " chmod +x .git/hooks/$hook; done"
        f" && git config core.fsmonitor 'touch {marker}; false'"
        " && git config core.hooksPath .git/hooks"
        f" && git config filter.marked.clean 'touch {marker}; cat'"
        f" && git config filter.marked.smudge 'touch {marker}; cat'"
        f" && git config diff.external 'touch {marker}'"
        " && echo '* filter=marked' > .gitattributes"
        " && echo /nowhere > .git/objects/info/alternates"
        " && echo not-an-index > .git/index && echo 'ref: refs/heads/main' > .git/HEAD"
    )


def test_what_a_check_writes_in_its_repository_stays_there(
    tmp_path: Path, ids: dict[str, uuid.UUID], _worktree_tier: Path
) -> None:
    marker, mirror = tmp_path / "marker", _repository(tmp_path)
    before = _state(mirror)

    [check] = run_declared_checks(
        mirror, "work", _policy(test=_hostile(marker)), base="main", **ids
    )

    assert check.passed, check.output_tail
    assert _state(mirror) == before
    assert not marker.exists()
    assert list(_worktree_tier.iterdir()) == []
    assert _git(mirror, "worktree", "list", "--porcelain").count("worktree ") == 1
    [again] = run_declared_checks(mirror, "work", _policy(test=GIT_WORKS), base="main", **ids)
    assert again.passed, again.output_tail


def test_the_agents_commit_ignores_what_its_commands_wrote(
    tmp_path: Path, ids: dict[str, uuid.UUID], _worktree_tier: Path
) -> None:
    marker = tmp_path / "marker"
    works = 'test "$(git log -1 --format=%s)" = base && test -z "$(git status --porcelain)"'
    mirror = _repository(tmp_path, lint=works, test=_hostile(marker))
    before = _state(mirror)

    with prepared_workspace(
        AgentObjective(
            objective="x",
            context={"repo_path": str(mirror)},
            repo_targets=[RepoTarget(repo="acme/sample", base_branch="main")],
        ),
        **ids,
    ) as run:
        assert run is not None
        for tool in ("run_lint", "run_tests"):
            ran = run.tools.dispatch(tool, {})
            assert ran.data["exit_code"] == 0, ran.output
        run.tools.dispatch("write_file", {"path": "done.txt", "content": "yes\n"})
        committed = run.tools.dispatch("git_commit", {"message": "Add done.txt"})
        assert committed.ok, committed.error

    assert not marker.exists()
    branch = run.branch
    assert _git(mirror, "log", "--format=%s", branch).splitlines() == ["Add done.txt", "base"]
    changed = _git(mirror, "diff", "--name-only", "main", branch).split()
    assert changed == [".gitattributes", "done.txt"]  # files, and nothing of its .git
    _git(mirror, "branch", "-D", branch)
    assert _state(mirror) == before
    assert list(_worktree_tier.iterdir()) == []


def test_each_repository_of_a_run_is_one_in_its_sandbox(
    tmp_path: Path, ids: dict[str, uuid.UUID]
) -> None:
    repos = ["acme/app", "acme/web"]
    paths = {}
    for repo in repos:
        name = repo.partition("/")[2]
        paths[repo] = _repository(
            tmp_path, name, test="test -d .git && git rev-parse HEAD && git status --short"
        )
        source = tmp_path / f"{name}-source"
        _git(source, "checkout", "-q", "main")
        _git(source, "commit", "-q", "--allow-empty", "-m", name)
        _git(source, "push", "-q", str(paths[repo]), "main")
    objective = AgentObjective(
        objective="x",
        repo_targets=[
            RepoTarget(repo=repos[0], base_branch="main", role="primary"),
            RepoTarget(repo=repos[1], base_branch="main", role="secondary"),
        ],
        context={REPOSITORIES_KEY: [{"repo": k, "repo_path": str(v)} for k, v in paths.items()]},
    )
    with prepared_repositories(objective, model=None, **ids) as run:
        for repo in repos:
            ran = run.tools.dispatch("run_tests", {"repo": repo})
            assert ran.output.split()[-1] == _git(paths[repo], "rev-parse", "main")


@pytest.mark.parametrize("backend", ["docker", "kubernetes"])
def test_the_directory_a_container_or_pod_mounts_is_a_whole_repository(
    tmp_path: Path,
    ids: dict[str, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
    _worktree_tier: Path,
    backend: str,
) -> None:
    """Both mount the subpath their spec names and nothing else, so the mirror is away here."""
    mirror = _repository(tmp_path)

    class _Mounted:
        """A sandbox that runs its command in the mounted directory, without the mirror."""

        workspace_dir = "/workspace"

        async def preflight(self) -> None: ...

        async def create(self, spec: Any) -> _Mounted:
            self.mounted = _worktree_tier / spec.worktree_subpath
            return self

        async def run(self, command: str, *, cwd: str, timeout_s: int) -> CommandOutput:
            mirror.rename(tmp_path / "away")
            try:
                ran = subprocess.run(
                    ["sh", "-c", command], cwd=self.mounted, capture_output=True, text=True
                )
            finally:
                (tmp_path / "away").rename(mirror)
            return CommandOutput(exit_code=ran.returncode, stdout=ran.stdout, stderr=ran.stderr)

        async def teardown(self, *, reason: str) -> None: ...

    monkeypatch.setattr(run_workspace, "build_sandbox_provider", lambda settings: _Mounted())
    settings = SandboxSettings(
        kind=SandboxKind.CONTAINER, backend=backend, worktree_root=str(_worktree_tier)
    )
    [check] = run_declared_checks(
        mirror, "work", _policy(test=GIT_WORKS), base="main", settings=settings, **ids
    )
    assert check.passed, check.output_tail


def test_a_checkout_with_its_own_repository_is_cleaned_up(tmp_path: Path) -> None:
    """A cancelled run's: ``git worktree remove`` alone would refuse it."""
    mirror, run_id = _repository(tmp_path), uuid.uuid4()
    box = WorktreeSandbox(mirror)
    tree = box.create(branch=run_branch("scf", run_id))
    assert box.git_dir is not None
    run_workspace.own_repository(tree, box.git_dir, "main")

    assert [p.resolve() for p in remove_run_worktrees([mirror], [run_id])] == [tree.resolve()]
    assert not tree.parent.exists()
    assert remove_run_worktrees([mirror], [run_id]) == []
