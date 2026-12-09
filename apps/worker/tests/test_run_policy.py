"""A run reads its policy from one place: its base branch, at one commit (#681).

The repository's default branch (``main``) and the run's base branch
(``integration``) declare different policies; every reader takes the base's.
"""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

import pytest

from scf_agent.sandbox.settings import SandboxSettings
from scf_contracts import AcceptanceCriterion, AgentObjective, SandboxKind
from scf_worker.agent_runner import with_tests_command
from scf_worker.review_rules import POLICY_COMMIT_KEY, pin_policy_commit, policy_at, policy_ref
from scf_worker.run_workspace import REVISION_BRANCH_KEY, ToolchainMissing, prepared_workspace

MAIN_POLICY = "repo_id: app\ntests_command: main-tests\n"
BASE_POLICY = "repo_id: app\ntests_command: python -m pytest\ncommands:\n  t: no-such-tool-xyz\n"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit_policy(repo: Path, text: str, message: str) -> None:
    (repo / ".forge" / "policy.yaml").write_text(text)
    _git(repo, "commit", "-q", "-am", message)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """``main`` (the default) and ``integration`` (the run's base) differ in policy."""
    root = tmp_path / "app"
    (root / ".forge").mkdir(parents=True)
    (root / ".forge" / "policy.yaml").write_text(MAIN_POLICY)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    _git(root, "checkout", "-q", "-b", "integration")
    _commit_policy(root, BASE_POLICY, "the integration branch's policy")
    _git(root, "checkout", "-q", "main")
    return root


def _objective(repo: Path, **context: object) -> AgentObjective:
    return AgentObjective(
        objective="change",
        repo_targets=[{"repo": "acme/app", "base_branch": "integration"}],  # type: ignore[list-item]
        acceptance_criteria=[AcceptanceCriterion(id="AC1", text="works")],
        context={"repo_path": str(repo), **context},
    )


def test_the_policy_commit_is_the_base_branchs_and_holds_when_it_moves(repo: Path) -> None:
    objective = pin_policy_commit(_objective(repo))
    pinned = objective.context[POLICY_COMMIT_KEY]
    assert pinned == _git(repo, "rev-parse", "integration")

    _git(repo, "checkout", "-q", "integration")
    _commit_policy(repo, "repo_id: app\ntests_command: later\n", "the base moves on")

    policy = policy_at(repo, policy_ref(objective))
    assert policy is not None
    assert policy.tests_command == "python -m pytest"


def test_tests_command_comes_from_the_base_branch_not_the_default(repo: Path) -> None:
    objective = with_tests_command(pin_policy_commit(_objective(repo)))

    assert objective.context["tests_command"] == "python -m pytest"


def test_the_preflight_checks_the_base_branchs_policy_not_a_revisions(repo: Path) -> None:
    """A revision works on the agent's own branch; its policy there loosens nothing."""
    _git(repo, "checkout", "-q", "-b", "forge/run-1", "integration")
    _commit_policy(repo, "repo_id: app\n", "the agent drops the declared command")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    objective = pin_policy_commit(
        _objective(repo, **{REVISION_BRANCH_KEY: {"branch": "forge/run-1", "head": head}})
    )

    with (
        pytest.raises(ToolchainMissing, match="no-such-tool-xyz"),
        prepared_workspace(
            objective,
            run_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            settings=SandboxSettings(kind=SandboxKind.WORKTREE),
        ),
    ):
        pytest.fail("the base branch's policy declares a missing tool")
