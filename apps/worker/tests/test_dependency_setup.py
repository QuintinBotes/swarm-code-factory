"""A policy's ``setup`` installs a run's dependencies before its offline checks (#693)."""

from __future__ import annotations

import os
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

from scf_agent.sandbox import SandboxError, SandboxStartupError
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
from scf_worker.held_out_check import COULD_NOT_START, run_scenario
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
        self.removable = True

    @property
    def checkout(self) -> Path:
        [spec] = self.live
        return Path(spec.host_worktree_path)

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

        for command in spec.setup_commands:
            await run(command, cwd="/workspace", timeout_s=1)
        return SimpleNamespace(
            run=run, teardown=teardown, workspace_dir="/workspace", removed=self.removable
        )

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
    (root / ".scf").mkdir(parents=True)
    (root / ".scf" / "policy.yaml").write_text(POLICY)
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
    policy = repo / ".scf" / "policy.yaml"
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
        assert "./changed.sh" in (workspace.path / ".scf" / "policy.yaml").read_text()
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


@pytest.mark.parametrize(
    ("tier", "instead"),
    [
        ({"kind": SandboxKind.WORKTREE}, "isolation: container"),
        ({"backend": "kubernetes"}, "SCF_SANDBOX_ALLOWED_IMAGES"),
    ],
)
def test_a_sandbox_that_cannot_hold_a_setup_to_its_registries_refuses_it(
    repo: Path, settings: SandboxSettings, sandboxes: _Sandboxes, tier: dict[str, Any], instead: str
) -> None:
    with pytest.raises(SandboxStartupError, match=instead):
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
            proof_map={"AC-1": {"kind": "keep", "tests": [".scf/policy.yaml"]}},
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


def test_a_sandbox_that_stays_after_the_setup_gets_no_successor(
    repo: Path, settings: SandboxSettings, sandboxes: _Sandboxes
) -> None:
    sandboxes.removable = False
    with pytest.raises(SandboxError, match="could not be removed"):
        _checks(repo, settings)
    assert len(sandboxes.specs) == 1


# --------------------------------------------------------------------------- #
# What joins the checkout after it is set up                                    #
# --------------------------------------------------------------------------- #

SCENARIO = [
    {"path": "held_out/check.sh", "content": "grep -q ok app.py\n"},
    {"path": "held_out/new/data.txt", "content": "data\n"},
]


@pytest.fixture
def scenario(
    repo: Path, settings: SandboxSettings, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], Any]:
    """Run :data:`SCENARIO` on a repository with ``app.py`` and both kinds of set-up."""
    monkeypatch.setattr(SandboxSettings, "from_env", lambda *_: settings)
    (repo / "app.py").write_text("ok\n")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo)]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "app"], check=True)
    policy = Policy.model_validate(
        {**yaml.safe_load(POLICY), "sandbox": {"setup_commands": ["prepare"]}}
    )
    return lambda: run_scenario(
        repo,
        "main",
        files=SCENARIO,
        command="sh held_out/check.sh",
        policy=policy,
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
    )


SET_UP = ("pnpm install --frozen-lockfile", "prepare")


@pytest.mark.parametrize("left_by", SET_UP)
def test_a_scenario_joins_the_checkout_once_it_is_set_up_and_runs_as_written(
    scenario: Callable[[], Any], sandboxes: _Sandboxes, left_by: str
) -> None:
    seen: dict[str, list[str]] = {}

    def answer(command: str) -> CommandOutput:
        tree = sandboxes.checkout
        seen[command] = [str(p.relative_to(tree)) for p in tree.rglob("*") if p.is_file()]
        if command == left_by:  # a link to the code under test, and one with its inode
            (tree / "held_out" / "new").mkdir(parents=True)
            (tree / "held_out" / "check.sh").symlink_to("../app.py")
            (tree / "held_out" / "new" / "data.txt").hardlink_to(tree / "app.py")
        if command == "sh held_out/check.sh":
            for file in SCENARIO:
                assert not (tree / file["path"]).is_symlink()
                assert (tree / file["path"]).read_text() == file["content"]
            assert (tree / "app.py").read_text() == "ok\n"
        return CommandOutput(exit_code=0)

    sandboxes.answer = answer
    assert scenario().passed
    for command in SET_UP:
        assert "app.py" in seen[command]
        # Nothing of the scenario: ``prepare`` may see what the setup left there.
        assert command != left_by or not [p for p in seen[command] if "held_out" in p]


@pytest.mark.parametrize("left", ["linked parent", "file as parent", "directory", "pipe parent"])
@pytest.mark.parametrize("left_by", SET_UP)
def test_a_scenario_whose_place_is_taken_does_not_run(
    scenario: Callable[[], Any],
    sandboxes: _Sandboxes,
    tmp_path: Path,
    left: str,
    left_by: str,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()

    def answer(command: str) -> CommandOutput:
        folder = sandboxes.checkout / "held_out"
        if command == left_by:
            if left == "linked parent":
                folder.symlink_to(outside)
            elif left == "file as parent":
                folder.write_text("x")
            elif left == "pipe parent":
                os.mkfifo(folder)
            else:
                (folder / "check.sh").mkdir(parents=True)
        return CommandOutput(exit_code=0)

    sandboxes.answer = answer
    assert scenario().reason == COULD_NOT_START
    assert "sh held_out/check.sh" not in [command for _, command, _ in sandboxes.ran]
    assert list(outside.iterdir()) == []


def test_the_heads_tests_join_the_base_once_it_is_set_up(
    repo: Path, settings: SandboxSettings, sandboxes: _Sandboxes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SandboxSettings, "from_env", lambda *_: settings)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo)]
    (repo / "tests").mkdir()
    (repo / "tests" / "old.sh").write_text("false\n")
    (repo / "tests" / "old.sh").chmod(0o755)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "a test"], check=True)
    subprocess.run([*git, "checkout", "-q", "-b", "agent"], check=True)
    (repo / "tests" / "old.sh").write_text("true\n")
    (repo / "tests" / "new.sh").write_text("true\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "agent change"], check=True)
    seen: list[tuple[str, bool]] = []

    def answer(command: str) -> CommandOutput:
        if command in ("pnpm install --frozen-lockfile", "sh tests/new.sh"):
            seen.append((command, (sandboxes.checkout / "tests" / "new.sh").is_file()))
            old = sandboxes.checkout / "tests" / "old.sh"
            assert os.access(old, os.X_OK)
            assert old.read_text() == ("true\n" if seen[-1][1] else "false\n")
        return CommandOutput(exit_code=0)

    sandboxes.answer = answer
    criterion_proof.prove_criteria(
        repo,
        base="main",
        head="agent",
        criteria=["AC-1"],
        proof_map={"AC-1": {"tests": ["tests/new.sh"]}},
        policy=_policy(tests_command="sh"),
        passed_checks=[],
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
    )
    on_base, on_head = seen[:2], seen[2:]
    assert on_base == [("pnpm install --frozen-lockfile", False), ("sh tests/new.sh", True)]
    assert on_head == [("pnpm install --frozen-lockfile", True), ("sh tests/new.sh", True)]


def test_a_red_team_scan_whose_setup_failed_keeps_its_output(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #913: the scan said only the exit code, not why the install failed.
    from scf_worker import red_team
    from scf_worker.run_workspace import CheckRun

    run = CheckRun(
        id="dependency_setup",
        exit_code=1,
        timed_out=False,
        started_at=datetime.now(UTC),
        duration_ms=10,
        output_tail=f"ERR_PNPM_OUTDATED_LOCKFILE {TOKEN}",
    )

    def failed(*_: Any, **__: Any) -> Any:
        raise SetupFailed(run)

    monkeypatch.setattr(red_team, "prepared_sandbox", failed)
    result = red_team.attack_change(
        repo,
        base="main",
        head="main",
        criteria=[],
        builder_model="claude-opus-4-8",
        adversary="gpt-4o",
        client=lambda model: SimpleNamespace(),  # type: ignore[arg-type,return-value]
        policy=_policy(),
        run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
    )
    assert result.evidence["reason"] == "red_team_failed"
    assert "ERR_PNPM_OUTDATED_LOCKFILE" in result.evidence["detail"]
    assert TOKEN not in result.evidence["detail"]
