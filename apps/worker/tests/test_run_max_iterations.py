"""A run's tool-turn cap comes from the setting or the repository policy (#637)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scf_agent.testing import ScriptedModelClient
from scf_contracts import AgentObjective
from scf_worker.agent_runner import build_agent_runner, run_max_iterations
from scf_worker.run_main import RUN_PROCESS_ALLOWED_ENV


@pytest.fixture(autouse=True)
def _no_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCF_AGENT_MAX_ITERATIONS", raising=False)
    monkeypatch.delenv("FORGE_AGENT_MAX_ITERATIONS", raising=False)


def _repo(tmp_path: Path, policy: str) -> Path:
    (tmp_path / ".forge").mkdir(parents=True)
    (tmp_path / ".forge" / "policy.yaml").write_text(policy)
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "init"]):
        subprocess.run([*git, *args], check=True)
    return tmp_path


def _objective(repo: Path | None = None) -> AgentObjective:
    context = {"repo_path": str(repo)} if repo else {}
    return AgentObjective(objective="x", context=context)


def test_the_default_is_40() -> None:
    assert run_max_iterations(_objective()) == 40


def test_the_setting_is_read_under_either_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCF_AGENT_MAX_ITERATIONS", "60")
    assert run_max_iterations(_objective()) == 60
    monkeypatch.delenv("SCF_AGENT_MAX_ITERATIONS")
    monkeypatch.setenv("FORGE_AGENT_MAX_ITERATIONS", "25")
    assert run_max_iterations(_objective()) == 25


def test_the_repository_policy_overrides_the_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SCF_AGENT_MAX_ITERATIONS", "60")
    repo = _repo(tmp_path, "repo_id: app\nmax_iterations: 90\n")
    assert run_max_iterations(_objective(repo)) == 90


def test_a_policy_without_it_or_unreadable_keeps_the_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SCF_AGENT_MAX_ITERATIONS", "60")
    assert run_max_iterations(_objective(_repo(tmp_path / "a", "repo_id: app\n"))) == 60
    bad = _repo(tmp_path / "b", "repo_id: app\nmax_iterations: 0\n")
    assert run_max_iterations(_objective(bad)) == 60


def test_the_runner_and_the_run_process_get_the_cap() -> None:
    runner = build_agent_runner(model_client=ScriptedModelClient([]), max_iterations=7)
    assert runner._max_iterations == 7
    assert {"SCF_AGENT_MAX_ITERATIONS", "FORGE_AGENT_MAX_ITERATIONS"} <= RUN_PROCESS_ALLOWED_ENV
