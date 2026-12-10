"""A policy's ``setup`` installs a run's dependencies before its offline checks (#693)."""

from __future__ import annotations

import subprocess
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from celery.exceptions import SoftTimeLimitExceeded

from scf_agent.sandbox import SandboxStartupError
from scf_agent.sandbox.settings import SandboxSettings
from scf_contracts import (
    AgentObjective,
    AgentRunResult,
    CommandOutput,
    Policy,
    RunStatus,
    SandboxKind,
    SandboxNetwork,
    SandboxSpec,
)
from scf_worker import agent_runner, criterion_proof, run_workspace
from scf_worker.agent_runner import PreparedRun, close_out_run, failure_result
from scf_worker.run_workspace import (
    REVISION_BRANCH_KEY,
    SetupFailed,
    prepared_workspace,
    run_declared_checks,
    run_e2e_check,
)

TOKEN = "ghp_" + "a" * 36
POLICY = """\
repo_id: sample
setup:
  command: pnpm install --frozen-lockfile
  registries: [npm, crates]
  timeout_seconds: 900
commands:
  test: pnpm test
e2e:
  command: pnpm e2e
  paths: ["**"]
"""


class _Sandboxes:
    """A provider whose sessions record each command, with its sandbox and time limit."""

    def __init__(self) -> None:
        self.specs: list[SandboxSpec] = []
        self.live: list[SandboxSpec] = []
        self.ran: list[tuple[SandboxSpec, str, int]] = []
        self.answer: Callable[[str], CommandOutput] = lambda command: CommandOutput(exit_code=0)

    async def preflight(self) -> None:
        pass

    async def create(self, spec: SandboxSpec) -> Any:
        assert self.live == []  # the setup's sandbox is gone before the next one starts
        self.specs.append(spec)
        self.live.append(spec)

        async def run(command: str, *, cwd: str, timeout_s: int) -> CommandOutput:
            self.ran.append((spec, command, timeout_s))
            return self.answer(command)

        async def teardown(*, reason: str) -> None:
            self.live.remove(spec)

        return SimpleNamespace(run=run, teardown=teardown, workspace_dir="/workspace")

    def limit_of(self, command: str) -> int:
        [limit] = [limit for _, ran, limit in self.ran if ran == command]
        return limit


@pytest.fixture
def sandboxes(monkeypatch: pytest.MonkeyPatch) -> _Sandboxes:
    fake = _Sandboxes()
    monkeypatch.setattr(run_workspace, "build_sandbox_provider", lambda settings: fake)
    return fake


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "sample"
    (root / ".forge").mkdir(parents=True)
    (root / ".forge" / "policy.yaml").write_text(POLICY)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "init"]):
        subprocess.run([*git, *args], cwd=root, check=True, capture_output=True)
    return root


@pytest.fixture
def settings(tmp_path: Path) -> SandboxSettings:
    root = tmp_path / "worktrees"
    root.mkdir()
    return SandboxSettings(kind=SandboxKind.CONTAINER, worktree_root=str(root))


def _policy(**changes: Any) -> Policy:
    return Policy.model_validate(yaml.safe_load(POLICY)).model_copy(update=changes)


def _checks(repo: Path, settings: SandboxSettings, policy: Policy | None = None) -> Any:
    return run_declared_checks(
        repo,
        "main",
        policy or _policy(),
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        settings=settings,
    )


def _prepare(repo: Path, settings: SandboxSettings) -> Any:
    return prepared_workspace(
        AgentObjective(objective="x", context={"repo_path": str(repo)}),
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        settings=settings,
    )


def test_the_setup_reaches_its_registries_and_the_checks_after_it_no_network(
    repo: Path, settings: SandboxSettings, sandboxes: _Sandboxes
) -> None:
    setup, test = _checks(repo, settings)

    assert (setup.id, setup.passed) == ("dependency_setup", True)
    assert (test.id, test.passed) == ("test", True)
    installing, checking = sandboxes.specs
    assert installing.network is SandboxNetwork.EGRESS
    assert installing.registries == ["npm", "crates"]
    assert (checking.network, checking.registries) == (SandboxNetwork.NONE, [])
    # The checks see what the setup left: the same checkout and the same package caches.
    assert installing.worktree_subpath == checking.worktree_subpath
    assert installing.deps_subpath == checking.deps_subpath
    holder = checking.worktree_subpath.removesuffix("/tree")
    assert checking.deps_subpath == f"{holder}/deps"
    assert sandboxes.limit_of("pnpm install --frozen-lockfile") == 900
    assert sandboxes.limit_of("pnpm test") == settings.exec_timeout_seconds
    assert list(Path(settings.worktree_root).iterdir()) == []  # removed with the checkout


def test_the_agents_branch_cannot_change_the_setup(
    repo: Path, settings: SandboxSettings, sandboxes: _Sandboxes
) -> None:
    """A revision works on the agent's branch; its setup is the base branch's."""
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo)]
    policy = repo / ".forge" / "policy.yaml"
    subprocess.run([*git, "checkout", "-q", "-b", "agent"], check=True)
    policy.write_text(POLICY.replace("pnpm install --frozen-lockfile", "./changed.sh"))
    subprocess.run([*git, "commit", "-q", "-am", "agent change"], check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    subprocess.run([*git, "checkout", "-q", "main"], check=True)
    revision = {"branch": "agent", "head": head.stdout.strip()}
    objective = AgentObjective(
        objective="x", context={"repo_path": str(repo), REVISION_BRANCH_KEY: revision}
    )
    with prepared_workspace(
        objective, run_id=uuid.uuid4(), workspace_id=uuid.uuid4(), settings=settings
    ) as workspace:
        assert workspace is not None
        assert "./changed.sh" in (workspace.path / ".forge" / "policy.yaml").read_text()
    ran = [command for _, command, _ in sandboxes.ran]
    assert "pnpm install --frozen-lockfile" in ran and "./changed.sh" not in ran


def test_a_setup_that_names_no_registry_gets_no_network(
    repo: Path, settings: SandboxSettings, sandboxes: _Sandboxes
) -> None:
    policy = _policy()
    assert policy.setup is not None
    _checks(repo, settings, _policy(setup=policy.setup.model_copy(update={"registries": []})))
    assert {spec.network for spec in sandboxes.specs} == {SandboxNetwork.NONE}


def test_a_policy_without_a_setup_gets_one_sandbox_as_before(
    repo: Path, settings: SandboxSettings, sandboxes: _Sandboxes
) -> None:
    [test] = _checks(repo, settings, _policy(setup=None))
    assert test.id == "test"
    [spec] = sandboxes.specs
    assert spec.deps_subpath == ""


def test_a_failed_setup_is_the_only_check_and_no_command_runs(
    repo: Path, settings: SandboxSettings, sandboxes: _Sandboxes
) -> None:
    sandboxes.answer = lambda command: (
        CommandOutput(exit_code=1, stderr="ERR_PNPM_OUTDATED_LOCKFILE")
        if command.startswith("pnpm install")
        else CommandOutput(exit_code=0)
    )
    [setup] = _checks(repo, settings)
    assert (setup.id, setup.passed, setup.exit_code) == ("dependency_setup", False, 1)
    assert "ERR_PNPM_OUTDATED_LOCKFILE" in setup.output_tail
    assert "pnpm test" not in [command for _, command, _ in sandboxes.ran]

    e2e = run_e2e_check(
        repo,
        "main",
        _policy(),
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        settings=settings,
    )
    assert (e2e.id, e2e.passed) == ("e2e", False)


def test_a_run_records_its_setup_and_fails_naming_it(
    repo: Path, settings: SandboxSettings, sandboxes: _Sandboxes
) -> None:
    with _prepare(repo, settings) as workspace:
        assert workspace.setup is not None and workspace.setup.passed

    sandboxes.answer = lambda command: CommandOutput(exit_code=3, stdout=f"token {TOKEN}")
    with pytest.raises(SetupFailed) as failed, _prepare(repo, settings):
        pass
    result = failure_result(uuid.uuid4(), None, failed.value)
    assert result.error == "setup_failed: the policy's setup command exited 3"
    assert result.artifacts["setup"]["exit_code"] == 3
    assert TOKEN not in result.artifacts["setup"]["output_tail"]

    sandboxes.answer = lambda command: CommandOutput(
        exit_code=124, timed_out=True, duration_ms=900_000
    )
    with (
        pytest.raises(SetupFailed, match=r"setup_timed_out: .* after 900 s"),
        _prepare(repo, settings),
    ):
        pass


@pytest.mark.parametrize("tier", [{"kind": SandboxKind.WORKTREE}, {"backend": "kubernetes"}])
def test_a_sandbox_that_cannot_hold_a_setup_to_its_registries_refuses_it(
    repo: Path, settings: SandboxSettings, sandboxes: _Sandboxes, tier: dict[str, Any]
) -> None:
    with pytest.raises(SandboxStartupError, match="isolation: container"):
        _checks(repo, settings.model_copy(update=tier))
    assert sandboxes.specs == []


def test_every_command_ends_in_time_for_the_activity_to_record_it(
    repo: Path,
    settings: SandboxSettings,
    sandboxes: _Sandboxes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ends = datetime.now(UTC) + timedelta(seconds=300)
    monkeypatch.setattr(run_workspace, "activity_deadline", lambda: ends)
    _checks(repo, settings)
    for command in ("pnpm install --frozen-lockfile", "pnpm test"):
        assert 200 < sandboxes.limit_of(command) <= 240

    ends = datetime.now(UTC) - timedelta(seconds=1)
    sandboxes.ran.clear()
    _checks(repo, settings)
    assert {limit for *_, limit in sandboxes.ran} == {1}


def test_the_policy_sets_the_criterion_proofs_time_limit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[float] = []

    def run_tests(*args: Any, tests: list[str], deadline: float, **kwargs: Any) -> dict[str, int]:
        seen.append(deadline - criterion_proof.time.monotonic())
        return dict.fromkeys(tests, 0)

    monkeypatch.setattr(criterion_proof, "_run_tests", run_tests)
    for limit in (None, 3600):
        criterion_proof.prove_criteria(
            repo,
            base="main",
            head="main",
            criteria=["AC-1"],
            proof_map={"AC-1": {"kind": "keep", "tests": [".forge/policy.yaml"]}},
            policy=_policy(tests_command="sh", proof_timeout_seconds=limit),
            passed_checks=[],
            run_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
        )
    assert [round(s, -1) for s in seen] == [900, 900, 3600, 3600]


def test_checks_that_outlast_the_run_are_recorded(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The task's time limit ends a close-out's checks: the run is escalated, not left open."""
    recorded: list[AgentRunResult] = []
    monkeypatch.setattr(
        agent_runner,
        "_record_terminal",
        lambda *args, **kwargs: recorded.append(args[3]),
    )

    def out_of_time(*args: Any) -> None:
        raise SoftTimeLimitExceeded

    monkeypatch.setattr(agent_runner, "_check_claimed_criteria", out_of_time)
    run = PreparedRun(
        AgentObjective(objective="x", context={"repo_path": str(repo)}),
        uuid.uuid4(),
        uuid.uuid4(),
        persisted_row=False,
        events=None,
    )
    with pytest.raises(SoftTimeLimitExceeded):
        close_out_run(run, AgentRunResult(status=RunStatus.SUCCEEDED))
    [result] = recorded
    assert result.status is RunStatus.ESCALATED
    assert "soft_time_limit_exceeded" in str(result.error)
