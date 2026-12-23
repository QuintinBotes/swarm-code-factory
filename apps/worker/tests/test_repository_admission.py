"""What a repository lacks for an unattended run, found before any spend (#609)."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker
from temporalio.testing import ActivityEnvironment

from scf_agent.sandbox import SandboxStartupError
from scf_contracts.orchestration_config import AgentRole, Effort
from scf_db.base import Base
from scf_db.models import (
    AgentRoleConfig,
    Project,
    RepositoryConnection,
    Task,
    WorkflowRun,
    Workspace,
)
from scf_worker import readiness, review
from scf_worker.readiness import readiness_gaps
from scf_worker.review import ReviewerRefused
from scf_worker.temporal_main import build_activities
from scf_workflow.temporal.payloads import GuardInputsRequest

WS = uuid.UUID("00000000-0000-0000-0000-000000000609")
REPO = "acme/app"
READY_POLICY = 'repo_id: app\ntests_command: "true"\ncommands:\n  tests: "true"\n'


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    made = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with made() as session:
        session.add(Workspace(id=WS, name="Acme", slug="acme"))
        session.commit()
    yield made
    engine.dispose()


@pytest.fixture
def mirrors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A worker set up for unattended runs, but for the repository's mirror."""
    root = tmp_path / "mirrors"
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(root))
    for name in ("SCF_GITHUB_APP_ID", "SCF_GITHUB_INSTALLATION_ID", "SCF_ALLOW_FAKE_ACTIVITIES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SCF_MODEL_PROVIDER", "anthropic")
    monkeypatch.setenv("SCF_MODEL_NAME", "claude-sonnet-4-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("SCF_SANDBOX_KIND", "worktree")
    monkeypatch.setattr(readiness, "reviewer_client", lambda _: None)  # its SDK is an extra
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    return root


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _mirror(mirrors: Path, tmp_path: Path, policy: str | None, source: str = "app.py") -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "README.md").write_text("app\n")
    (work / source).write_text("")
    if policy is not None:
        file = work / readiness.POLICY_RELATIVE_PATH
        file.parent.mkdir(parents=True)
        file.write_text(policy)
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    bare = mirrors / str(WS) / "acme" / "app"
    bare.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))


def _roles(
    factory: sessionmaker[Session], *, reviewer: str = "gpt-4o", adversary: str = "gpt-4o"
) -> None:
    with factory() as session:
        for role, model in ((AgentRole.REVIEWER, reviewer), (AgentRole.ADVERSARY, adversary)):
            session.add(
                AgentRoleConfig(workspace_id=WS, role=role, model_or_tier=model, effort=Effort.HIGH)
            )
        session.commit()


def _codes(factory: sessionmaker[Session], base: str = "main") -> list[str]:
    gaps = readiness_gaps(factory, workspace_id=WS, repo=REPO, base=base)
    assert all(gap["detail"] for gap in gaps)
    return [gap["code"] for gap in gaps]


def test_a_repository_with_everything_has_no_gap(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path
) -> None:
    _mirror(mirrors, tmp_path, READY_POLICY)
    _roles(factory)
    assert _codes(factory) == []


@pytest.mark.parametrize(("source", "gaps"), [("App.cs", ["sast_missing"]), ("app.py", [])])
def test_semgrep_is_a_gap_only_for_a_repository_it_analyses(
    factory: sessionmaker[Session],
    mirrors: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    gaps: list[str],
) -> None:
    _mirror(mirrors, tmp_path, READY_POLICY, source)
    _roles(factory)
    monkeypatch.setattr(shutil, "which", lambda n: None if n == "semgrep" else f"/usr/bin/{n}")
    assert _codes(factory) == gaps


def test_every_gap_is_listed_at_once(
    factory: sessionmaker[Session],
    mirrors: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mirror(mirrors, tmp_path, "repo_id: app\n")
    monkeypatch.setattr(shutil, "which", lambda _: None)
    assert _codes(factory) == [
        "no_tests_command",
        "no_checks_declared",
        "reviewer_not_configured",
        "red_team_not_configured",
        "sast_missing",
    ]


@pytest.mark.parametrize(
    ("policy", "gap"),
    [(None, "policy_missing"), ("repo_id: [", "policy_invalid")],
)
def test_a_policy_that_cannot_be_read_is_a_gap(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path, policy: str | None, gap: str
) -> None:
    _mirror(mirrors, tmp_path, policy)
    _roles(factory)
    assert _codes(factory) == [gap]


def test_a_branch_the_mirror_does_not_hold_is_a_gap(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path
) -> None:
    _mirror(mirrors, tmp_path, READY_POLICY)
    _roles(factory)
    assert _codes(factory, base="develop") == ["policy_unreadable"]


def test_a_repository_the_worker_cannot_fetch_is_a_gap(
    factory: sessionmaker[Session], mirrors: Path
) -> None:
    _roles(factory)
    assert _codes(factory) == ["repository_unavailable"]


def test_reviewer_and_adversary_must_be_of_another_family_than_the_builder(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path
) -> None:
    _mirror(mirrors, tmp_path, READY_POLICY)
    _roles(factory, reviewer="claude-opus-4-1", adversary="claude-opus-4-1")
    assert _codes(factory) == ["reviewer_same_family", "red_team_same_family"]


def test_a_model_of_no_known_family_is_a_gap(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path
) -> None:
    _mirror(mirrors, tmp_path, READY_POLICY)
    _roles(factory, reviewer="mystery-1", adversary="mystery-1")
    assert _codes(factory) == ["reviewer_family_unknown", "red_team_family_unknown"]


def test_a_role_whose_provider_has_no_key_is_not_configured(
    factory: sessionmaker[Session],
    mirrors: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mirror(mirrors, tmp_path, READY_POLICY)
    _roles(factory)

    def no_key(model: str) -> None:
        raise ReviewerRefused("reviewer_not_configured", f"no API key for {model}")

    monkeypatch.setattr(readiness, "reviewer_client", no_key)
    assert _codes(factory) == ["reviewer_not_configured", "red_team_not_configured"]


def test_a_red_team_the_workspace_turned_off_is_no_gap(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path
) -> None:
    _mirror(mirrors, tmp_path, READY_POLICY)
    _roles(factory, adversary="off")
    assert _codes(factory) == []


def test_a_program_the_sandbox_lacks_is_a_gap_that_names_it(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path
) -> None:
    _mirror(mirrors, tmp_path, READY_POLICY.replace('tests: "true"', "tests: no-such-tool-609 x"))
    _roles(factory)
    gaps = readiness_gaps(factory, workspace_id=WS, repo=REPO, base="main")
    assert gaps == [{"code": "toolchain_missing", "detail": "toolchain_missing: no-such-tool-609"}]


def test_a_sandbox_that_does_not_start_is_a_gap(
    factory: sessionmaker[Session],
    mirrors: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mirror(mirrors, tmp_path, READY_POLICY)
    _roles(factory)

    def no_sandbox(*_: object, **__: object) -> None:
        raise SandboxStartupError("the daemon is not reachable")

    monkeypatch.setattr(readiness, "_sandbox_commands", no_sandbox)
    assert _codes(factory) == ["sandbox_unavailable"]


def test_admission_does_not_install_the_dependencies(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path
) -> None:
    """A policy's setup may take longer than admission does, and reaches the network (#693)."""
    _mirror(mirrors, tmp_path, READY_POLICY + "setup:\n  command: exit 1\n")
    _roles(factory)
    assert _codes(factory) == []


def _admission(
    factory: sessionmaker[Session], *, connected: bool, others: tuple[str, ...] = ()
) -> list[dict[str, str]]:
    with factory() as session:
        if connected:
            session.add(RepositoryConnection(workspace_id=WS, repo_id=REPO, name=REPO))
        project = Project(workspace_id=WS, name="Core", key="CORE")
        session.add(project)
        session.flush()
        task = Task(
            workspace_id=WS,
            project_id=project.id,
            key="CORE-1",
            title="guarded",
            repo_targets=[
                {"repo": REPO, "base_branch": "main", "role": "primary"},
                *({"repo": other, "role": "secondary"} for other in others),
            ],
        )
        session.add(task)
        session.flush()
        run = WorkflowRun(workspace_id=WS, task_id=task.id, engine_backend="temporal")
        session.add(run)
        session.commit()
        request = GuardInputsRequest(workflow_run_id=run.id, workspace_id=WS, phase="admission")
    activities = build_activities(factory)
    return asyncio.run(ActivityEnvironment().run(activities.load_guard_inputs, request)).gaps


def test_admission_reads_the_runs_repository(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path
) -> None:
    _mirror(mirrors, tmp_path, None)
    _roles(factory)
    assert [gap["code"] for gap in _admission(factory, connected=True)] == ["policy_missing"]


def test_admission_holds_several_repositories_where_runs_have_their_own_unit(
    factory: sessionmaker[Session], mirrors: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before anything is cloned or spent: a unit is given one repository (#240, #381)."""
    monkeypatch.setenv("SCF_RUN_EXECUTOR", "docker")
    [gap] = _admission(factory, connected=True, others=("acme/web",))
    assert gap["code"] == "needs_inline_executor"
    assert "SCF_RUN_EXECUTOR=inline" in gap["detail"]


def test_admission_leaves_an_unconnected_repository_to_the_execute_guard(
    factory: sessionmaker[Session], mirrors: Path
) -> None:
    assert _admission(factory, connected=False) == []


def test_the_task_answers_the_route_with_the_same_list(
    factory: sessionmaker[Session], mirrors: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(readiness, "create_session_factory", lambda: factory)
    _roles(factory)
    assert [g["code"] for g in readiness.readiness_task(str(WS), REPO, "main")] == [
        "repository_unavailable"
    ]


def test_the_codex_cli_reviews_a_builder_on_the_claude_cli(
    factory: sessionmaker[Session],
    mirrors: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#840: ready while the bridge has Codex and runs Claude; each lack is a gap."""
    _mirror(mirrors, tmp_path, READY_POLICY)
    _roles(factory, reviewer="local-cli:codex", adversary="local-cli:codex")
    health: dict[str, object] = {"clis": ["claude", "codex"], "cli_by_name": True}
    monkeypatch.setattr(review, "bridge_health", lambda _url: health)
    monkeypatch.setattr(readiness, "reviewer_client", review.reviewer_client)
    monkeypatch.delenv("SCF_MODEL_PROVIDER")
    monkeypatch.setenv("SCF_LOCAL_CLI_ENABLED", "1")
    monkeypatch.setenv("SCF_CLI_BRIDGE_URL", "http://bridge.test")
    monkeypatch.setenv("SCF_CLI_BRIDGE_TOKEN", "t0ken")
    assert _codes(factory) == []

    health["clis"] = ["claude"]
    assert _codes(factory) == ["reviewer_not_configured", "red_team_not_configured"]
    health["clis"] = ["codex", "claude"]  # the bridge's builder would be Codex too
    assert _codes(factory) == ["reviewer_same_family", "red_team_same_family"]
