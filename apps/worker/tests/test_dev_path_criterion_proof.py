"""A development-path run proves its task's acceptance criteria with the declared tests (#444).

Found in an end-to-end run on the dev stack: the agent wrote a correct ``slugify`` and its
tests, but could not run them, claimed no criterion, and the run was escalated. The dev
compose stack has no Temporal, so #384's gate never ran. Close-out now runs #384's proof
itself. On a local git repository and the worktree sandbox; each test is a shell script
the repository's ``tests_command`` (``sh``) runs.
"""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest

from scf_contracts import AgentObjective, AgentRunResult
from scf_contracts.enums import RunStatus
from scf_worker import agent_runner as agent_runner_module
from scf_worker.agent_runner import PreparedRun, close_out_run

POLICY = 'repo_id: app\ntests_command: "sh"\n'
BRANCH = "forge/run-444"
CHANGE = {
    "slug.py": "def slugify(s):\n    return s.lower()\n",
    "tests/slug_ok.sh": "grep -q lower slug.py\n",  # fails before, passes after
    "tests/always.sh": "true\n",  # passes before: proves nothing
}
CRITERIA = [{"id": "AC-1", "text": "lowercases"}, {"id": "AC-2", "text": "keeps words"}]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture(autouse=True)
def sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORGE_SANDBOX_KIND", "worktree")


def _repo(tmp_path: Path, policy: str | None) -> tuple[Path, str, str]:
    """A repository whose ``main`` declares ``policy`` and whose run branch commits ``CHANGE``."""
    repo = tmp_path / "repo"
    repo.mkdir()
    if policy is not None:
        (repo / ".forge").mkdir()
        (repo / ".forge" / "policy.yaml").write_text(policy)
    (repo / "README.md").write_text("app\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "checkout", "-q", "-b", BRANCH)
    for path, content in CHANGE.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "agent change")
    _git(repo, "checkout", "-q", "main")
    return repo, _git(repo, "rev-parse", "main"), _git(repo, "rev-parse", BRANCH)


def _closed_out(
    tmp_path: Path,
    proof_map: dict[str, Any],
    *,
    policy: str | None = POLICY,
    claimed: list[str] | None = None,
) -> AgentRunResult:
    """Close out a succeeded development-path run (deliver=True) that claimed ``claimed``."""
    repo, base, head = _repo(tmp_path, policy)
    objective = AgentObjective.model_validate(
        {
            "objective": "add slugify",
            "task_id": str(uuid.uuid4()),
            "repo_targets": [{"repo": "acme/app"}],
            "acceptance_criteria": CRITERIA,
            "context": {"repo_path": str(repo)},
        }
    )
    result = AgentRunResult(
        run_id=uuid.uuid4(),
        status=RunStatus.SUCCEEDED,
        # By default "I couldn't run pytest with these tools"
        acceptance_criteria_satisfied=claimed or [],
        artifacts={"base_commit": base, "head_commit": head, "criterion_proof": proof_map},
    )
    run = PreparedRun(objective, uuid.uuid4(), uuid.uuid4(), persisted_row=False, events=None)
    close_out_run(run, result)
    return result


def test_the_declared_tests_prove_every_criterion_and_the_run_succeeds(tmp_path: Path) -> None:
    """Criteria 1-3: the worker runs the tests on base and candidate and records them."""
    result = _closed_out(
        tmp_path,
        {
            "AC-1": {"tests": ["tests/slug_ok.sh"]},
            "AC-2": {"kind": "keep", "tests": ["tests/always.sh"]},
        },
    )

    assert result.status is RunStatus.SUCCEEDED, result.error
    assert result.needs_human is False
    assert result.acceptance_criteria_satisfied == ["AC-1", "AC-2"]
    criteria = {c["id"]: c for c in result.artifacts["criteria"]}
    assert criteria["AC-1"]["before"] != [0] and criteria["AC-1"]["after"] == [0]  # red, green
    assert (criteria["AC-2"]["before"], criteria["AC-2"]["after"]) == ([0], [0])
    assert {c["verdict"] for c in criteria.values()} == {"proven"}


def test_a_test_that_passed_before_proves_nothing_and_the_run_is_escalated(
    tmp_path: Path,
) -> None:
    """Criteria 2-3: #384's red/green rule; any unproven criterion escalates (#434)."""
    result = _closed_out(
        tmp_path,
        {"AC-1": {"tests": ["tests/slug_ok.sh"]}, "AC-2": {"tests": ["tests/always.sh"]}},
    )

    assert result.status is RunStatus.ESCALATED
    assert result.needs_human is True
    assert result.acceptance_criteria_satisfied == ["AC-1"]
    assert result.error is not None and "AC-2: passed_before" in result.error


def test_no_declared_tests_command_escalates_and_names_it(tmp_path: Path) -> None:
    """Criterion 4: nothing can be proven, and the reason says what is missing."""
    result = _closed_out(
        tmp_path, {"AC-1": {"tests": ["tests/slug_ok.sh"]}}, policy="repo_id: app\n"
    )

    assert result.status is RunStatus.ESCALATED
    assert result.needs_human is True
    assert result.error is not None and "tests_command" in result.error


def test_no_tests_command_leaves_claimed_criteria_unsatisfied(tmp_path: Path) -> None:
    """#568: criteria the agent claimed but nothing proved are not reported satisfied."""
    result = _closed_out(
        tmp_path,
        {"AC-1": {"tests": ["tests/slug_ok.sh"]}},
        policy="repo_id: app\n",
        claimed=["AC-1", "AC-2"],
    )

    assert result.status is RunStatus.ESCALATED
    assert result.error is not None and result.error.startswith("no_tests_command")
    assert result.artifacts["criteria"] == {"proven": [], "claimed": ["AC-1", "AC-2"]}
    assert result.acceptance_criteria_satisfied == []


def test_the_proof_is_384s(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Criterion 2: close-out calls #384's ``prove_criteria``; there is no second rule."""
    calls: list[dict[str, Any]] = []
    real = agent_runner_module.prove_criteria

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(agent_runner_module, "prove_criteria", spy)

    _closed_out(tmp_path, {"AC-1": {"tests": ["tests/slug_ok.sh"]}})

    [call] = calls
    assert call["criteria"] == ["AC-1", "AC-2"]
