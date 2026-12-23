"""``scf.run_agent`` and ``scf.pause_and_notify`` for a workflow run (#250 criteria 3, 5, 6).

Through ``build_activities`` with ``SCF_ALLOW_FAKE_ACTIVITIES`` unset, on a local
bare mirror, the worktree sandbox and the offline scripted model (tests only).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import subprocess
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

import scf_worker.agent_runner as agent_runner_module
import scf_worker.model_fallback as model_fallback_module
import scf_worker.temporal_services as temporal_services_module
from scf_agent.providers import ModelProviderBusy
from scf_agent.testing import ScriptedModelClient, finish_response, tool_response
from scf_api.services.agent_dispatch import EXECUTION_TARGET_KEY, EXTERNAL_RUNNER
from scf_api.services.spec_version_service import record_version
from scf_contracts import (
    AgentObjective,
    AgentRunResult,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    SpecManifest,
    TokenUsage,
)
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    AgentRunEvent,
    ApprovalRequest,
    ApprovalStatus,
    Project,
    RepositoryConnection,
    SkillProfile,
    Task,
    WorkflowRun,
    Workspace,
)
from scf_db.models.enums import ExecutionMode, RunStatus
from scf_obs.cost.models import ModelUsage
from scf_worker.approval_activity import make_create_approval_fn
from scf_worker.review import builder_models
from scf_worker.run_workspace import run_branch, run_worktree
from scf_worker.temporal_main import build_activities
from scf_workflow.temporal.ids import activity_idempotency_key, agent_run_id
from scf_workflow.temporal.payloads import (
    AgentRunResultDTO,
    ApprovalInput,
    NotifyInput,
    ResumeAgentInput,
    RunAgentInput,
    RunChecksInput,
)

WS = uuid.UUID("00000000-0000-0000-0000-0000000000a6")
REPO = "acme/app"


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    # The run body records the agent run through the worker's global factory.
    monkeypatch.setattr(agent_runner_module, "create_session_factory", lambda: session_factory)
    yield session_factory
    engine.dispose()


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "mirrors"
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(root))
    monkeypatch.setenv("SCF_SANDBOX_KIND", "worktree")
    monkeypatch.setenv("SCF_ALLOW_SCRIPTED_AGENT", "1")
    for name in (
        "SCF_ALLOW_FAKE_ACTIVITIES",
        "SCF_MODEL_PROVIDER",
        "SCF_RECORD_RUNS",
        "SCF_GITHUB_APP_ID",
        "SCF_GITHUB_INSTALLATION_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    work = tmp_path / "work"
    work.mkdir()
    (work / "README.md").write_text("app\n")
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    path = root / str(WS) / "acme" / "app"
    path.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(path))
    return path


def _seed(
    factory: sessionmaker[Session],
    *,
    connected: bool = True,
    target: dict[str, str] | None = None,
    default_branch: str = "main",
) -> tuple[uuid.UUID, uuid.UUID]:
    with factory() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.flush()
        if connected:
            s.add(
                RepositoryConnection(
                    workspace_id=WS, repo_id=REPO, name=REPO, default_branch=default_branch
                )
            )
        project = Project(workspace_id=WS, name="Core", key="CORE")
        s.add(project)
        s.flush()
        task = Task(
            workspace_id=WS,
            project_id=project.id,
            key="CORE-7",
            title="Add a health endpoint",
            repo_targets=[target or {"repo": REPO, "base_branch": "main", "branch_prefix": "scf"}],
        )
        s.add(task)
        s.flush()
        run = WorkflowRun(workspace_id=WS, task_id=task.id, engine_backend="temporal")
        s.add(run)
        s.commit()
        return run.id, task.id


def _input(run_id: uuid.UUID, task_id: uuid.UUID, key: str = "k-0") -> RunAgentInput:
    return RunAgentInput(
        workflow_run_id=run_id, task_id=task_id, workspace_id=WS, attempt=0, idempotency_key=key
    )


async def _run(factory: sessionmaker[Session], inp: RunAgentInput) -> AgentRunResultDTO:
    result = await ActivityEnvironment().run(build_activities(factory).run_agent, inp)
    assert isinstance(result, AgentRunResultDTO)
    return result


async def test_the_agent_runs_the_tasks_objective_in_a_worktree_of_the_run_branch(
    factory: sessionmaker[Session], mirror: Path
) -> None:
    run_id, task_id = _seed(factory)

    result = await _run(factory, _input(run_id, task_id))

    assert result.status == "succeeded"
    assert result.branch_name is not None and result.branch_name.startswith("scf/")
    assert result.head_commit_sha == _git(mirror, "rev-parse", f"refs/heads/{result.branch_name}")
    with factory() as s:
        row = s.get(AgentRun, result.agent_run_id)
        assert row is not None
        assert row.workflow_run_id == run_id
        assert row.task_id == task_id
        assert row.status == RunStatus.SUCCEEDED
        assert row.inputs["objective"] == "Add a health endpoint"
        assert row.output is not None and row.output["artifacts"]["branch"] == result.branch_name
    assert len(_git(mirror, "worktree", "list").splitlines()) == 1, "the run's worktree is gone"


async def test_with_the_docker_executor_the_agent_step_runs_in_the_runs_own_unit(
    factory: sessionmaker[Session], mirror: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#240: the Compose default reaches the runs that change a repository."""
    monkeypatch.setenv("SCF_RUN_EXECUTOR", "docker")
    launched: list[tuple[AgentObjective, str]] = []

    def in_unit(objective: AgentObjective, executor: str) -> AgentRunResult:
        launched.append((objective, executor))
        artifacts = {"branch": "scf/run-x", "head_commit": "a" * 40}
        return AgentRunResult(status="succeeded", artifacts=artifacts)

    def inline(*_a: object, **_k: object) -> None:
        raise AssertionError("the loop ran inside the worker")

    monkeypatch.setattr(temporal_services_module, "run_in_unit", in_unit)
    monkeypatch.setattr(temporal_services_module, "run_agent_objective", inline)
    run_id, task_id = _seed(factory)

    result = await _run(factory, _input(run_id, task_id))

    assert (result.status, result.branch_name) == ("succeeded", "scf/run-x")
    [(objective, executor)] = launched
    assert executor == "docker"
    assert objective.context["agent_run_id"] == str(result.agent_run_id)


async def test_the_agent_runs_the_objective_kept_on_the_run(
    factory: sessionmaker[Session], mirror: Path
) -> None:
    """#171: an issue-triggered run keeps the objective built from the re-fetched
    issue; the agent runs that, not one rebuilt from the task title."""
    run_id, task_id = _seed(factory)
    kept = {
        "objective": "Make widgets accessible",
        "description": "Fix the widget.",
        "task_id": str(task_id),
        "repo_targets": [{"repo": REPO, "base_branch": "main", "branch_prefix": "scf"}],
        "acceptance_criteria": [{"id": "AC-1", "text": "Widget renders"}],
        # Server-owned keys never come from a kept objective; its own keys do.
        "context": {"repo_path": "/etc", "tracker": {"connection_id": "x"}, "note": "kept"},
    }
    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "trigger": {"source": "issue", "source_label": "github:a/b#1", "objective": kept},
        }
        task = s.get(Task, task_id)
        assert task is not None
        task.allowed_actions = ["read_repo", "write_code"]
        task.restricted_actions = ["run_command"]
        s.commit()

    result = await _run(factory, _input(run_id, task_id))

    with factory() as s:
        row = s.get(AgentRun, result.agent_run_id)
        assert row is not None
        assert row.inputs["objective"] == "Make widgets accessible"
        assert row.inputs["description"] == "Fix the widget."
        assert [c["text"] for c in row.inputs["acceptance_criteria"]] == ["Widget renders"]
        # The task still sets what the agent may do.
        assert row.inputs["allowed_actions"] == ["read_repo", "write_code"]
        assert row.inputs["restricted_actions"] == ["run_command"]
        context = row.inputs["context"]
        assert "repo_path" not in context and "tracker" not in context
        assert context["note"] == "kept"
        assert context["agent_run_id"] == str(result.agent_run_id)
        assert context["workflow_run_id"] == str(run_id)
        assert context["repo_full_name"] == REPO
        # The issue's text is untrusted (ADR-0014): the prompt fences it under its source.
        assert context["source"] == "github:a/b#1"


async def test_the_next_attempt_sees_the_checks_that_failed(
    factory: sessionmaker[Session], mirror: Path
) -> None:
    """#172 criterion 5: the builder's next attempt gets the failing command ids and
    their output tails in its objective context."""
    run_id, task_id = _seed(factory)
    failed = {
        "attempt": 0,
        "head_commit": "abc",
        "no_checks_declared": False,
        "checks": [
            {"id": "tests", "exit_code": 1, "passed": False, "output_tail": "E assert 1 == 2"},
            {"id": "lint", "exit_code": 0, "passed": True, "output_tail": ""},
        ],
    }
    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        run.context = {**run.context, "checks": [failed]}
        s.commit()

    result = await _run(
        factory, RunAgentInput(run_id, task_id, WS, attempt=1, idempotency_key="k-1")
    )

    with factory() as s:
        row = s.get(AgentRun, result.agent_run_id)
        assert row is not None
        assert row.inputs["context"]["failing_checks"] == [
            {"id": "tests", "exit_code": 1, "output_tail": "E assert 1 == 2"}
        ]


async def test_a_repeated_idempotency_key_finds_the_same_agent_run(
    factory: sessionmaker[Session], mirror: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, task_id = _seed(factory)
    first = await _run(factory, _input(run_id, task_id))
    calls: list[object] = []
    monkeypatch.setattr(agent_runner_module, "run_objective", lambda *a: calls.append(a))

    again = await _run(factory, _input(run_id, task_id))

    assert again == first
    assert calls == [], "the agent did not run a second time"
    with factory() as s:
        assert len(s.scalars(select(AgentRun)).all()) == 1


async def test_a_new_attempt_key_is_a_new_agent_run(
    factory: sessionmaker[Session], mirror: Path
) -> None:
    run_id, task_id = _seed(factory)

    first = await _run(factory, _input(run_id, task_id, key="k-0"))
    second = await _run(factory, _input(run_id, task_id, key="k-1"))

    assert first.agent_run_id != second.agent_run_id


async def test_the_first_agent_run_has_the_id_its_starter_was_given(
    factory: sessionmaker[Session], mirror: Path
) -> None:
    """#276: POST /agent/runs returns ``agent_run_id(run)`` before the agent runs.
    Called with the workflow's own key for its first attempt, the agent step
    creates the agent run under that id."""
    run_id, task_id = _seed(factory)
    key = activity_idempotency_key(run_id, "run_agent", 0)

    result = await _run(factory, _input(run_id, task_id, key=key))

    assert result.agent_run_id == agent_run_id(run_id)
    with factory() as s:
        assert s.get(AgentRun, agent_run_id(run_id)) is not None


async def test_a_task_naming_no_base_runs_from_the_registered_default_branch(
    factory: sessionmaker[Session], mirror: Path, tmp_path: Path
) -> None:
    """#681: no base given, the run checks out the connection's default branch, not main."""
    work = tmp_path / "work"
    _git(work, "checkout", "-q", "-b", "dev")
    (work / "DEV").write_text("only on dev\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "dev moves ahead of main")
    _git(work, "push", "-q", str(mirror), "dev")
    run_id, task_id = _seed(
        factory, target={"repo": REPO, "branch_prefix": "scf"}, default_branch="dev"
    )

    result = await _run(factory, _input(run_id, task_id))

    dev = _git(mirror, "rev-parse", "refs/heads/dev")
    with factory() as s:
        row = s.get(AgentRun, result.agent_run_id)
        assert row is not None and row.output is not None
        assert row.output["artifacts"]["base_commit"] == dev
        assert row.output["artifacts"]["policy_commit"] == dev
        task = s.get(Task, task_id)
        assert task is not None
        # Stored: the checks, the gates and the pull request read the same base.
        assert task.repo_targets[0]["base_branch"] == "dev"


async def test_a_repository_the_workspace_has_not_connected_is_refused(
    factory: sessionmaker[Session], mirror: Path
) -> None:
    run_id, task_id = _seed(factory, connected=False)

    with pytest.raises(ApplicationError) as caught:
        await _run(factory, _input(run_id, task_id))

    assert caught.value.type == "RepoNotConnected"
    assert caught.value.non_retryable is True
    with factory() as s:
        assert s.scalars(select(AgentRun)).all() == []


async def test_a_supervised_task_is_refused_rather_than_run_as_one_agent(
    factory: sessionmaker[Session], mirror: Path
) -> None:
    run_id, task_id = _seed(factory)
    with factory() as s:
        task = s.get(Task, task_id)
        assert task is not None
        task.execution_mode = ExecutionMode.SUPERVISED_MULTI_AGENT
        s.commit()

    with pytest.raises(ApplicationError) as caught:
        await _run(factory, _input(run_id, task_id))

    assert caught.value.type == "ExecutionModeNotSupported"
    assert caught.value.non_retryable is True
    with factory() as s:
        assert s.scalars(select(AgentRun)).all() == []


# -- a line's agent station (#327) ------------------------------------------ #


def _station(run_id: uuid.UUID, task_id: uuid.UUID, **changes: Any) -> RunAgentInput:
    inp = _input(run_id, task_id, key=changes.pop("key", "station:implement:1"))
    values = {
        "station_visit_id": uuid.uuid4(),
        "role": "implementer",
        "skill_profile": "implementer",
        "objective": "Make the failing tests pass.",
        "context_template": "implementation",
        "max_tokens": 1000,
        **changes,
    }
    return dataclasses.replace(inp, **values)


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> Callable[..., ScriptedModelClient]:
    """The scripted model every run of the test gets."""

    def use(*responses: ModelResponse, **kwargs: Any) -> ScriptedModelClient:
        client = ScriptedModelClient(list(responses), **kwargs)
        monkeypatch.setattr(agent_runner_module, "_scripted_client", lambda: client)
        return client

    return use


async def test_a_station_agent_gets_its_objective_role_and_only_the_stations_tools(
    factory: sessionmaker[Session], mirror: Path, model: Callable[..., ScriptedModelClient]
) -> None:
    run_id, task_id = _seed(factory)
    client = model(
        finish_response("Nothing is wrong.\nDECISION: approve", confidence=0.9),
    )
    station = _station(
        run_id,
        task_id,
        role="reviewer",
        objective="Judge the change.",
        decisions=["approve", "reject"],
    )

    result = await _run(factory, station)

    assert (result.status, result.decision, result.confidence) == ("succeeded", "approve", 0.9)
    assert result.summary_ref == "Nothing is wrong."
    asked = client.requests[0]
    assert "Judge the change." in asked.system and "reviewer station" in asked.system
    assert "one of: approve, reject" in asked.system
    offered = {t["name"] for t in asked.tools}
    assert {"read_file", "search_code"} <= offered
    assert not offered & {"write_file", "edit_file", "git_commit", "run_tests"}
    with factory() as s:
        row = s.get(AgentRun, result.agent_run_id)
        assert row is not None
        assert (row.role, row.inputs["allowed_actions"]) == ("reviewer", ["read_repo", "read_spec"])


async def test_a_station_agent_is_refused_where_runs_have_their_own_unit(
    factory: sessionmaker[Session],
    mirror: Path,
    model: Callable[..., ScriptedModelClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#240: the station's loop never runs in the worker instead of a unit."""
    monkeypatch.setenv("SCF_RUN_EXECUTOR", "docker")
    run_id, task_id = _seed(factory)
    client = model(finish_response("Done.\nDECISION: succeeded"))

    with pytest.raises(ApplicationError, match="SCF_RUN_EXECUTOR=inline") as refused:
        await _run(factory, _station(run_id, task_id, role="reviewer"))

    assert refused.value.type == "ActivityNotConfigured" and refused.value.non_retryable
    assert client.requests == []
    with factory() as s:
        assert s.scalars(select(AgentRun)).all() == []


async def test_a_run_over_several_repositories_is_refused_where_runs_have_their_own_unit(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#381: a unit is given one repository, so it would leave the others unchanged."""
    monkeypatch.setenv("SCF_RUN_EXECUTOR", "docker")
    run_id, task_id = _seed(factory)
    with factory() as s:
        task = s.get_one(Task, task_id)
        task.repo_targets = [
            {"repo": REPO, "role": "primary"},
            {"repo": "acme/web", "role": "secondary"},
        ]
        s.commit()

    with pytest.raises(ApplicationError, match="SCF_RUN_EXECUTOR=inline") as refused:
        await _run(factory, _input(run_id, task_id))

    assert refused.value.type == "ActivityNotConfigured" and refused.value.non_retryable
    with factory() as s:
        assert s.scalars(select(AgentRun)).all() == []


def test_a_run_for_an_external_runner_gets_no_unit(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#208: it waits for its runner, whatever the executor is."""
    monkeypatch.setenv("SCF_RUN_EXECUTOR", "docker")

    def in_unit(*_a: object, **_k: object) -> None:
        raise AssertionError("a unit was launched for an external runner's task")

    prepared: list[uuid.UUID] = []
    monkeypatch.setattr(temporal_services_module, "run_in_unit", in_unit)
    monkeypatch.setattr(temporal_services_module, "prepare_external_run", prepared.append)
    run_id, task_id = _seed(factory)
    with factory() as s:
        trigger = {EXECUTION_TARGET_KEY: EXTERNAL_RUNNER, "started_by": f"user:{uuid.uuid4()}"}
        s.get_one(WorkflowRun, run_id).context = {"trigger": trigger}
        s.commit()

    # The service itself: the activity around it waits for the runner.
    result = temporal_services_module.agent_run_service(factory)(_input(run_id, task_id))

    assert result.status == "parked"
    assert prepared == [result.agent_run_id]


async def test_a_station_agent_cannot_use_a_tool_its_role_lacks(
    factory: sessionmaker[Session], mirror: Path, model: Callable[..., ScriptedModelClient]
) -> None:
    run_id, task_id = _seed(factory)
    model(
        tool_response("write_file", {"path": "app.py", "content": "x = 1\n"}),
        tool_response("git_commit", {"message": "Change"}),
        finish_response("Done.\nDECISION: succeeded"),
    )

    result = await _run(factory, _station(run_id, task_id, role="reviewer"))

    assert result.status == "awaiting_input"  # it asked past its role: a person looks
    assert result.head_commit_sha == _git(mirror, "rev-parse", "main")
    worktree = run_worktree(mirror, run_branch("scf", run_id))
    assert worktree is not None and not (worktree / "app.py").exists()


async def test_a_tester_station_writes_test_files_only(
    factory: sessionmaker[Session], mirror: Path, model: Callable[..., ScriptedModelClient]
) -> None:
    run_id, task_id = _seed(factory)
    model(
        tool_response("write_file", {"path": "tests/../app.py", "content": "no\n"}),
        tool_response("edit_file", {"path": "README.md", "old_text": "app", "new_text": "no"}),
        tool_response("write_file", {"path": "tests/test_app.py", "content": "assert 0\n"}),
        tool_response("git_commit", {"message": "Define done"}),
        finish_response("Tests are red.\nDECISION: succeeded"),
    )

    result = await _run(factory, _station(run_id, task_id, role="tester"))

    assert result.status == "succeeded"
    changed = _git(mirror, "diff", "--name-only", "main", str(result.head_commit_sha))
    assert changed == "tests/test_app.py"


async def test_stations_of_one_run_share_its_branch_and_worktree(
    factory: sessionmaker[Session], mirror: Path, model: Callable[..., ScriptedModelClient]
) -> None:
    run_id, task_id = _seed(factory)
    for visit in ("1", "2"):
        model(
            tool_response("write_file", {"path": f"{visit}.py", "content": "x = 1\n"}),
            tool_response("git_commit", {"message": f"Visit {visit}"}),
            finish_response("Done.\nDECISION: succeeded"),
        )
        result = await _run(factory, _station(run_id, task_id, key=f"station:implement:{visit}"))

    branch = run_branch("scf", run_id)
    assert result.branch_name == branch
    assert _git(mirror, "log", "--format=%s", f"main..{branch}") == "Visit 2\nVisit 1"
    assert run_worktree(mirror, branch) is not None  # the run's cleanup removes it


async def test_the_task_and_the_skill_profile_only_narrow_a_stations_tools(
    factory: sessionmaker[Session], mirror: Path, model: Callable[..., ScriptedModelClient]
) -> None:
    run_id, task_id = _seed(factory)
    with factory() as s:
        s.add(
            SkillProfile(
                workspace_id=WS,
                name="readers",
                behavior={"name": "readers", "allowed_actions": ["read_repo", "open_pr"]},
            )
        )
        s.commit()
    client = model(default=finish_response("DECISION: succeeded"))

    await _run(factory, _station(run_id, task_id, skill_profile="readers"))
    assert {t["name"] for t in client.requests[0].tools} <= {
        "read_file",
        "list_dir",
        "search_code",
        "finish",
    }

    with factory() as s:
        task = s.get(Task, task_id)
        assert task is not None
        task.restricted_actions = ["read_repo", "write_code", "run_tests"]
        s.commit()
    client = model(default=finish_response("DECISION: succeeded"))
    await _run(factory, _station(run_id, task_id, key="station:implement:2"))
    assert {t["name"] for t in client.requests[0].tools} <= {"finish"}  # none, not every one


async def test_a_stations_token_cap_stops_the_agent_and_is_what_it_reports(
    factory: sessionmaker[Session], mirror: Path, model: Callable[..., ScriptedModelClient]
) -> None:
    run_id, task_id = _seed(factory)
    step = tool_response("list_dir", {"path": "."})
    client = model(
        default=step.model_copy(update={"usage": TokenUsage(input_tokens=0, output_tokens=60)})
    )

    result = await _run(factory, _station(run_id, task_id, max_tokens=100))

    assert len(client.requests) == 2  # 120 of 100 tokens: the third call never left
    assert (result.status, result.stop_reason) == ("failed", "budget")
    assert result.tokens_used == 120


@pytest.mark.parametrize(
    ("output", "decisions"),
    [
        ("All good.", ["approve"]),
        ("DECISION: merge", ["approve"]),
        ("DECISION: approve\nand one more thing", ["approve"]),
        ("All good.", None),
        ("DECISION: failed", None),
    ],
)
async def test_a_missing_or_undeclared_decision_carries_no_confidence(
    factory: sessionmaker[Session],
    mirror: Path,
    model: Callable[..., ScriptedModelClient],
    output: str,
    decisions: list[str] | None,
) -> None:
    """The line parks a visit of low confidence (``test_station_agent_*`` run it there)."""
    run_id, task_id = _seed(factory)
    model(finish_response(output, confidence=1.0))

    result = await _run(factory, _station(run_id, task_id, decisions=decisions))

    assert (result.status, result.decision, result.confidence) == ("succeeded", None, 0.0)


async def test_a_station_agent_that_asks_for_a_person_awaits_input(
    factory: sessionmaker[Session], mirror: Path, model: Callable[..., ScriptedModelClient]
) -> None:
    run_id, task_id = _seed(factory)
    model(finish_response("Which API version?", needs_human=True))
    assert (await _run(factory, _station(run_id, task_id))).status == "awaiting_input"


async def test_a_repeated_station_call_returns_the_first_result(
    factory: sessionmaker[Session], mirror: Path, model: Callable[..., ScriptedModelClient]
) -> None:
    run_id, task_id = _seed(factory)
    client = model(finish_response("Done.\nDECISION: succeeded"))
    first = await _run(factory, _station(run_id, task_id))

    assert await _run(factory, _station(run_id, task_id)) == first
    assert len(client.requests) == 1


async def test_a_station_agent_delivers_nothing_and_writes_to_no_tracker(
    factory: sessionmaker[Session],
    mirror: Path,
    model: Callable[..., ScriptedModelClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also with a tracker on the run and credentials a finalizer could use."""
    run_id, task_id = _seed(factory)
    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        tracker = {"connection_id": str(uuid.uuid4()), "external_id": "ENG-1"}
        run.context = {**run.context, "trigger": {"source": "issue", "tracker": tracker}}
        s.commit()

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a station agent delivered")

    for name in ("_finalize", "push_branch", "push_and_open_pr"):
        monkeypatch.setattr(agent_runner_module, name, refuse)
    monkeypatch.setattr("scf_worker.tasks.pm_dispatch.post_run_writeback", refuse)
    model(
        tool_response("write_file", {"path": "app.py", "content": "x = 1\n"}),
        tool_response("git_commit", {"message": "Change"}),
        finish_response("Done.\nDECISION: succeeded"),
    )

    result = await _run(factory, _station(run_id, task_id))

    assert result.status == "succeeded"
    with factory() as s:
        row = s.get(AgentRun, result.agent_run_id)
        assert row is not None and row.output is not None
        assert not {"pull_request", "delivery"} & set(row.output["artifacts"])


async def test_a_run_outside_the_workspace_is_refused(
    factory: sessionmaker[Session], mirror: Path
) -> None:
    _, task_id = _seed(factory)

    with pytest.raises(ApplicationError) as caught:
        await _run(factory, _input(uuid.uuid4(), task_id))

    assert caught.value.type == "WorkflowRunNotFound"


async def test_resume_agent_still_refuses(factory: sessionmaker[Session], mirror: Path) -> None:
    """Criterion 6: nothing on the acting path produces ``awaiting_input`` yet."""
    run_id, task_id = _seed(factory)
    inp = ResumeAgentInput(run_id, task_id, WS, None, attempt=0, idempotency_key="k")

    with pytest.raises(ApplicationError) as caught:
        await ActivityEnvironment().run(build_activities(factory).resume_agent, inp)

    assert caught.value.type == "ActivityNotConfigured"


# -- criterion 5: scf.pause_and_notify ------------------------------------ #


def _notify(run_id: uuid.UUID, key: str = "n-0") -> NotifyInput:
    return NotifyInput(
        workflow_run_id=run_id,
        workspace_id=WS,
        reason="retry budget exhausted",
        kind="pause_and_notify",
        idempotency_key=key,
    )


def _state_events(factory: sessionmaker[Session]) -> list[AgentRunEvent]:
    with factory() as s:
        return list(
            s.scalars(select(AgentRunEvent).where(AgentRunEvent.type == "thread.state")).all()
        )


async def test_a_pause_is_recorded_once_on_the_runs_latest_agent_run(
    factory: sessionmaker[Session], mirror: Path
) -> None:
    run_id, task_id = _seed(factory)
    earlier = await _run(factory, _input(run_id, task_id, key="k-0"))
    agent = await _run(factory, _input(run_id, task_id, key="k-1"))
    with factory() as s:  # SQLite's clock is too coarse to order two quick runs
        row = s.get(AgentRun, earlier.agent_run_id)
        assert row is not None
        row.created_at = datetime(2026, 1, 1, tzinfo=UTC)
        s.commit()
    notify = build_activities(factory).pause_and_notify

    assert await ActivityEnvironment().run(notify, _notify(run_id)) is True
    assert await ActivityEnvironment().run(notify, _notify(run_id)) is True  # a retry

    (event,) = _state_events(factory)
    assert event.run_id == agent.agent_run_id
    assert event.enforcement == "gated"
    assert event.summary == "retry budget exhausted"
    assert event.payload["state"] == "awaiting_input"
    assert event.payload["kind"] == "pause_and_notify"


async def test_a_pause_before_any_agent_run_reports_no_effect(
    factory: sessionmaker[Session], mirror: Path
) -> None:
    run_id, _ = _seed(factory)

    sent = await ActivityEnvironment().run(
        build_activities(factory).pause_and_notify, _notify(run_id)
    )

    assert sent is False
    assert _state_events(factory) == []


async def test_a_pause_for_a_run_outside_the_workspace_is_refused(
    factory: sessionmaker[Session], mirror: Path
) -> None:
    _seed(factory)

    with pytest.raises(ApplicationError) as caught:
        await ActivityEnvironment().run(
            build_activities(factory).pause_and_notify, _notify(uuid.uuid4())
        )

    assert caught.value.type == "WorkflowRunNotFound"


async def test_the_failures_come_from_the_latest_earlier_attempt(
    factory: sessionmaker[Session], mirror: Path
) -> None:
    run_id, task_id = _seed(factory)

    def attempt(n: int, check_id: str) -> dict[str, object]:
        check = {"id": check_id, "exit_code": 1, "passed": False, "output_tail": check_id}
        return {"attempt": n, "head_commit": "abc", "no_checks_declared": False, "checks": [check]}

    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        run.context = {**run.context, "checks": [attempt(1, "lint"), attempt(0, "tests")]}
        s.commit()

    result = await _run(
        factory, RunAgentInput(run_id, task_id, WS, attempt=2, idempotency_key="k-2")
    )

    with factory() as s:
        row = s.get(AgentRun, result.agent_run_id)
        assert row is not None
        assert [c["id"] for c in row.inputs["context"]["failing_checks"]] == ["lint"]


async def test_a_retry_after_no_declared_checks_is_told_so(
    factory: sessionmaker[Session], mirror: Path
) -> None:
    run_id, task_id = _seed(factory)
    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        none_declared = {"attempt": 0, "head_commit": "abc", "no_checks_declared": True}
        run.context = {**run.context, "checks": [none_declared]}
        s.commit()

    result = await _run(
        factory, RunAgentInput(run_id, task_id, WS, attempt=1, idempotency_key="k-1")
    )

    with factory() as s:
        row = s.get(AgentRun, result.agent_run_id)
        assert row is not None
        assert [c["id"] for c in row.inputs["context"]["failing_checks"]] == ["no_checks_declared"]


async def test_the_builders_model_is_recorded_on_its_run(
    factory: sessionmaker[Session], mirror: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#173: the independent reviewer is checked against the builder's model family."""
    monkeypatch.setattr(temporal_services_module, "configured_model", lambda: "claude-opus-5-5")
    run_id, task_id = _seed(factory)

    result = await _run(factory, _input(run_id, task_id))

    with factory() as s:
        row = s.get(AgentRun, result.agent_run_id)
        assert row is not None
        assert (row.model, row.role) == ("claude-opus-5-5", "primary")


async def test_the_builder_never_sees_a_held_out_scenario(
    factory: sessionmaker[Session], mirror: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#258 criterion 6 (the builder's side): a scenario drafted for the task reaches
    no model prompt, tool result or record of the builder's run."""
    from scf_db.models import AgentRunEvent
    from scf_db.models.held_out import HeldOutScenario

    marker = "HELD-OUT-MARKER-builder-31c"
    run_id, task_id = _seed(factory)
    with factory() as s:
        s.add(
            HeldOutScenario(
                workspace_id=WS,
                task_id=task_id,
                title="hidden",
                files=[{"path": "tests/held_out.py", "content": marker}],
                command=f"echo {marker}",
                drafted_by="agent:verifier/gpt-6-astra",
            )
        )
        s.commit()
    builder = ScriptedModelClient([], default=finish_response("Done", confidence=0.9))
    monkeypatch.setattr(agent_runner_module, "_scripted_client", lambda: builder)

    result = await _run(factory, _input(run_id, task_id))

    assert builder.requests, "the builder ran"
    seen = [r.model_dump_json() for r in builder.requests]
    with factory() as s:
        row = s.get(AgentRun, result.agent_run_id)
        assert row is not None
        seen.append(json.dumps([row.inputs, row.output, row.steps], default=str))
        seen.extend(json.dumps(e.payload, default=str) for e in s.scalars(select(AgentRunEvent)))
    assert not any(marker in record for record in seen)


async def test_the_builder_never_learns_its_run_was_selected_for_audit(
    factory: sessionmaker[Session], mirror: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#403 criterion 2: a run selected for a person's audit, then built again, shows
    the builder nothing of it in its prompt, context, tools or records."""
    from scf_api.services.change_audit import select_for_audit
    from scf_db.models import AgentRunEvent

    marker = "AUDIT-SAMPLE-MARKER-403-e7a"
    run_id, task_id = _seed(factory)
    with factory() as s:
        s.get_one(Workspace, WS).settings = {"audit_sample_rate": 1}
        audit = select_for_audit(s, s.get_one(WorkflowRun, run_id), [marker])
        assert audit is not None
        audit.note = marker
        audit_id = str(audit.id)
        s.commit()
    builder = ScriptedModelClient([], default=finish_response("Done", confidence=0.9))
    monkeypatch.setattr(agent_runner_module, "_scripted_client", lambda: builder)

    result = await _run(factory, _input(run_id, task_id))

    assert builder.requests, "the builder ran"
    seen = [r.model_dump_json() for r in builder.requests]
    with factory() as s:
        row = s.get_one(AgentRun, result.agent_run_id)
        seen.append(json.dumps([row.inputs, row.output, row.steps], default=str))
        seen.append(json.dumps(s.get_one(WorkflowRun, run_id).context, default=str))
        seen.extend(json.dumps(e.payload, default=str) for e in s.scalars(select(AgentRunEvent)))
    for hidden in (marker, audit_id, "audit_sample", "change_audit"):
        assert not any(hidden in record for record in seen), hidden


# -- #821: the plan a person approved ----------------------------------------- #


def _save_spec(factory: sessionmaker[Session], task_id: uuid.UUID, text: str) -> None:
    """Save a version of the task's spec whose one requirement says ``text``."""
    manifest = SpecManifest.model_validate(
        {"id": "SPEC-9", "name": "Health", "requirements": [{"id": "R1", "text": text}]}
    )
    with factory() as s:
        version = record_version(
            s, workspace_id=WS, manifest=manifest, spec_md="", manifest_yaml="", created_by=None
        )
        s.get_one(Task, task_id).spec_id = version.spec_id
        s.commit()


async def _plan_gate(
    factory: sessionmaker[Session],
    run_id: uuid.UUID,
    task_id: uuid.UUID,
    status: ApprovalStatus = ApprovalStatus.APPROVED,
) -> None:
    """Open the run's plan gate as the workflow does, and record a person's decision."""
    approval_id = await make_create_approval_fn(factory)(
        ApprovalInput(
            workflow_run_id=run_id,
            workspace_id=WS,
            task_id=task_id,
            gate="plan",
            summary="",
            idempotency_key=f"{run_id}:approval:plan:5",
        )
    )
    with factory() as s:
        row = s.get_one(ApprovalRequest, approval_id)
        row.status, row.decided_at = status, datetime.now(UTC)
        s.commit()


@pytest.fixture
def builder(monkeypatch: pytest.MonkeyPatch) -> ScriptedModelClient:
    client = ScriptedModelClient([], default=finish_response("Done", confidence=0.9))
    monkeypatch.setattr(agent_runner_module, "_scripted_client", lambda: client)
    return client


async def test_the_builder_gets_the_version_of_the_plan_a_person_approved(
    factory: sessionmaker[Session], mirror: Path, builder: ScriptedModelClient
) -> None:
    """A spec saved after the approval changes nothing for this run, on any attempt."""
    run_id, task_id = _seed(factory)
    _save_spec(factory, task_id, "Answer GET /health")
    await _plan_gate(factory, run_id, task_id)
    _save_spec(factory, task_id, "Answer GET /later")

    first = await _run(factory, _input(run_id, task_id))
    retry = await _run(
        factory, RunAgentInput(run_id, task_id, WS, attempt=1, idempotency_key="k-1")
    )

    prompts = [r.model_dump_json() for r in builder.requests]
    assert len(prompts) >= 2
    for prompt in prompts:
        assert "SPEC-9, version 1" in prompt
        assert "Answer GET /health" in prompt and "/later" not in prompt
    with factory() as s:
        kept = s.get_one(WorkflowRun, run_id).context["plan"]
        for result in (first, retry):
            given = s.get_one(AgentRun, result.agent_run_id).inputs["context"]["approved_plan"]
            assert given == kept
            assert (given["spec"], given["spec_version"]) == ("SPEC-9", 1)


async def test_a_plan_changed_after_its_approval_stops_the_run_before_its_agent(
    factory: sessionmaker[Session], mirror: Path, builder: ScriptedModelClient
) -> None:
    run_id, task_id = _seed(factory)
    _save_spec(factory, task_id, "Answer GET /health")
    await _plan_gate(factory, run_id, task_id)
    with factory() as s:
        run = s.get_one(WorkflowRun, run_id)
        # Its recorded hash still reads as approved: the plan's own text decides.
        steps = [{**run.context["plan"]["steps"][0], "text": "Answer GET /later"}]
        run.context = {**run.context, "plan": {**run.context["plan"], "steps": steps}}
        s.commit()

    with pytest.raises(ApplicationError) as caught:
        await _run(factory, _input(run_id, task_id))

    assert (caught.value.type, caught.value.non_retryable) == ("PlanChanged", True)
    assert builder.requests == []
    with factory() as s:
        assert s.scalars(select(AgentRun)).all() == []


async def test_a_run_with_no_plan_tells_its_builder_there_is_none(
    factory: sessionmaker[Session], mirror: Path, builder: ScriptedModelClient
) -> None:
    run_id, task_id = _seed(factory)
    await _plan_gate(factory, run_id, task_id)

    result = await _run(factory, _input(run_id, task_id))

    assert "This run has no approved plan." in builder.requests[0].model_dump_json()
    with factory() as s:
        given = s.get_one(AgentRun, result.agent_run_id).inputs["context"]["approved_plan"]
    assert "this task has none" in given["missing"]


@pytest.mark.parametrize("status", [ApprovalStatus.PENDING, ApprovalStatus.REJECTED])
async def test_a_plan_no_person_approved_is_not_given_to_the_builder(
    factory: sessionmaker[Session],
    mirror: Path,
    builder: ScriptedModelClient,
    status: ApprovalStatus,
) -> None:
    run_id, task_id = _seed(factory)
    _save_spec(factory, task_id, "Answer GET /health")
    await _plan_gate(factory, run_id, task_id, status)

    result = await _run(factory, _input(run_id, task_id))

    assert "GET /health" not in builder.requests[0].model_dump_json()
    with factory() as s:
        given = s.get_one(AgentRun, result.agent_run_id).inputs["context"]["approved_plan"]
    assert given == {"missing": "No person approved one."}


class _Provider:
    """A provider's SDK client: not the scripted one, whose calls are never metered."""

    def __init__(self, *responses: ModelResponse | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[ModelRequest] = []

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        turn = self.responses.pop(0)
        if isinstance(turn, Exception):
            raise turn
        return turn

    def stream(self, request: ModelRequest) -> Iterator[ModelStreamEvent]:
        raise NotImplementedError


async def test_a_run_falls_back_to_its_second_provider_and_says_so(
    factory: sessionmaker[Session], mirror: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#944: the outage is in the run's events, its result, its commits and the ledger."""
    usage = TokenUsage(input_tokens=10, output_tokens=1)
    spare = _Provider(
        *(
            turn.model_copy(update={"model": "gpt-6.1-sol", "usage": usage})
            for turn in (
                tool_response("write_file", {"path": "health.py", "content": "OK = True\n"}),
                tool_response("git_commit", {"message": "feat: add health"}),
                finish_response("Done", confidence=0.9),
            )
        )
    )
    built = {
        "anthropic": _Provider(ModelProviderBusy("overloaded", retry_after=3600)),
        "openai": spare,
    }
    monkeypatch.setattr(
        model_fallback_module, "build_model_client", lambda config, **_: built[config.provider]
    )
    recorded: list[ModelUsage] = []
    meter = SimpleNamespace(record=recorded.append)
    monkeypatch.setattr(agent_runner_module, "process_usage_meter", lambda: meter)
    monkeypatch.setenv("SCF_MODEL_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-a")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-b")
    monkeypatch.setenv("SCF_MODEL_FALLBACKS", "builder=gpt-6.1-sol")
    run_id, task_id = _seed(factory)

    result = await _run(factory, _input(run_id, task_id))

    assert result.status == "succeeded" and len(spare.requests) == 3
    assert {(u.provider, u.model) for u in recorded} == {("openai", "gpt-6.1-sol")}
    assert "Assisted-by: scf-agent:gpt-6.1-sol" in _git(
        mirror, "log", "-1", "--format=%B", str(result.head_commit_sha)
    )
    with factory() as s:
        row = s.get_one(AgentRun, result.agent_run_id)
        assert row.output is not None
        fell_back = row.output["artifacts"]["model_fallback"]
        assert (fell_back["from"], fell_back["to"]) == ("claude-opus-5-5", "gpt-6.1-sol")
        events = [e.payload for e in s.scalars(select(AgentRunEvent))]
        assert [e["to"] for e in events if e.get("kind") == "model_fallback"] == ["gpt-6.1-sol"]
        # The reviewer has to be independent of both.
        assert builder_models(s, row) == ["gpt-6.1-sol", "claude-opus-5-5"]


# --- an attempt after failed checks continues on the last one's commit (#1071) --- #


def _attempts(monkeypatch: pytest.MonkeyPatch, *files: dict[str, str] | None) -> list[Any]:
    """Builders that commit ``files`` in turn, one mapping per attempt; ``None`` gives up."""
    built: list[ScriptedModelClient] = []

    def scripted() -> ScriptedModelClient:
        given = files[len(built)]
        turns = []
        for name, content in (given or {}).items():
            repo, _, path = name.rpartition(":")
            own = {"repo": repo} if repo else {}
            turns += [
                tool_response("write_file", {**own, "path": path, "content": content}),
                tool_response("git_commit", {**own, "message": f"Change {path}"}),
            ]
        done = finish_response("Done", confidence=0.9 if given is not None else 0.0)
        built.append(ScriptedModelClient([*turns, done], default=done))
        return built[-1]

    monkeypatch.setattr(agent_runner_module, "_scripted_client", scripted)
    return built


async def _attempt(
    factory: sessionmaker[Session], run_id: uuid.UUID, task_id: uuid.UUID, attempt: int, **more: Any
) -> dict[str, Any]:
    """Run ``attempt``'s agent under the workflow's own key, and what it recorded."""
    key = activity_idempotency_key(run_id, "run_agent", attempt)
    result = await _run(factory, RunAgentInput(run_id, task_id, WS, attempt, key, **more))
    with factory() as s:
        row = s.get_one(AgentRun, result.agent_run_id)
        assert row.output is not None
        return {**row.output["artifacts"], "row": row, "sets": row.output["repo_change_sets"]}


def _checked(factory: sessionmaker[Session], run_id: uuid.UUID, *failed: int, **more: Any) -> None:
    """Record that the checks of each attempt in ``failed`` failed."""
    lint = {"id": "lint", "exit_code": 1, "passed": False, "output_tail": "E501"}
    with factory() as s:
        run = s.get_one(WorkflowRun, run_id)
        records = [{"attempt": n, "checks": [lint], **more} for n in failed]
        run.context = {**run.context, "checks": records}
        s.commit()


@pytest.mark.parametrize("failure", [{}, {"checks": [], "held_out": {"failed": 1}}])
async def test_an_attempt_after_failed_checks_continues_on_the_last_ones_commit(
    factory: sessionmaker[Session],
    mirror: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: dict[str, Any],
) -> None:
    """Its commit has the first one as parent, and what is recorded is the whole change."""
    models = iter(["gpt-6.1-sol", "claude-opus-5-5"])
    monkeypatch.setattr(temporal_services_module, "configured_model", lambda: next(models))
    builders = _attempts(monkeypatch, {"health.py": "OK = 1\n"}, {"ready.py": "OK = 1\n"})
    run_id, task_id = _seed(factory)
    first = await _attempt(factory, run_id, task_id, 0)
    _checked(factory, run_id, 0, **failure)

    second = await _attempt(factory, run_id, task_id, 1)

    assert _git(mirror, "rev-parse", f"{second['head_commit']}^") == first["head_commit"]
    assert second["base_commit"] == first["base_commit"] == _git(mirror, "rev-parse", "main")
    assert second["first_commit_at"] == first["first_commit_at"]
    [change] = second["sets"]
    assert change["changed_files"] == ["health.py", "ready.py"]
    with factory() as s:  # the reviewer has to be independent of both attempts' models
        assert builder_models(s, second["row"]) == ["claude-opus-5-5", "gpt-6.1-sol"]
    told = "This run has already committed work"
    assert [told in (b.requests[0].system or "") for b in builders] == [False, True]


async def test_an_attempt_starts_from_the_base_when_there_is_no_commit_to_continue(
    factory: sessionmaker[Session], mirror: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last attempt committed nothing, was escalated, or its commit is gone."""
    _attempts(monkeypatch, {}, {"a.py": "1\n"}, {"b.py": "1\n"}, {"c.py": "1\n"})
    run_id, task_id = _seed(factory)
    main = _git(mirror, "rev-parse", "main")
    nothing = await _attempt(factory, run_id, task_id, 0)
    assert nothing["head_commit"] == main
    _checked(factory, run_id, 0)
    escalated = await _attempt(factory, run_id, task_id, 1)
    assert _git(mirror, "rev-parse", f"{escalated['head_commit']}^") == main
    with factory() as s:
        s.get_one(AgentRun, escalated["row"].id).status = RunStatus.ESCALATED
        s.commit()
    _checked(factory, run_id, 0, 1)
    gone = await _attempt(factory, run_id, task_id, 2)
    assert _git(mirror, "rev-parse", f"{gone['head_commit']}^") == main
    with factory() as s:
        row = s.get_one(AgentRun, gone["row"].id)
        output = dict(row.output or {})
        row.output = {**output, "artifacts": {**output["artifacts"], "head_commit": "f" * 40}}
        s.commit()
    _checked(factory, run_id, 0, 1, 2)

    last = await _attempt(factory, run_id, task_id, 3)

    assert _git(mirror, "rev-parse", f"{last['head_commit']}^") == main


async def test_an_attempt_never_builds_on_a_commit_that_failed_the_secret_scan(
    factory: sessionmaker[Session], mirror: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scan reads every commit: with that one below it, no later one could pass."""
    _attempts(monkeypatch, {"key.py": "1\n"}, {"health.py": "1\n"})
    run_id, task_id = _seed(factory)
    await _attempt(factory, run_id, task_id, 0)
    found = {"id": "secret_scan", "exit_code": 1, "passed": False, "output_tail": "key.py:1"}
    _checked(factory, run_id, 0, checks=[found])

    second = await _attempt(factory, run_id, task_id, 1)

    main = _git(mirror, "rev-parse", "main")
    assert _git(mirror, "rev-parse", f"{second['head_commit']}^") == main


async def test_an_attempt_starts_from_the_base_when_the_last_commit_conflicts_with_it(
    factory: sessionmaker[Session], mirror: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _attempts(monkeypatch, {"health.py": "OK = 1\n"}, {"ready.py": "OK = 1\n"})
    run_id, task_id = _seed(factory)
    await _attempt(factory, run_id, task_id, 0)
    _checked(factory, run_id, 0)
    work = tmp_path / "work"
    (work / "health.py").write_text("someone else's\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "the base moves on")
    _git(work, "push", "-q", str(mirror), "main")

    second = await _attempt(factory, run_id, task_id, 1)

    main = _git(mirror, "rev-parse", "main")
    assert _git(mirror, "rev-parse", f"{second['head_commit']}^") == main
    assert second["base_commit"] == main


async def test_a_retry_within_a_revision_continues_on_the_revision(
    factory: sessionmaker[Session], mirror: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revision starts at the pull request's head, its retry at the revision's."""
    _attempts(monkeypatch, *({f"{name}.py": "1\n"} for name in "abc"))
    run_id, task_id = _seed(factory)
    opened = await _attempt(factory, run_id, task_id, 0)
    with factory() as s:
        run = s.get_one(WorkflowRun, run_id)
        pull = {"branch": opened["branch"], "head": opened["head_commit"], "number": 1}
        run.context = {**run.context, "pull_request": pull}
        s.commit()
    review = {"review_id": 1, "body": "Rename it."}
    revision = await _attempt(factory, run_id, task_id, 1, review=review)
    _checked(factory, run_id, 1)

    retry = await _attempt(factory, run_id, task_id, 2, review=review)

    log = _git(mirror, "log", "--format=%H", f"main..{retry['head_commit']}").splitlines()
    assert log == [retry["head_commit"], revision["head_commit"], opened["head_commit"]]
    assert retry["branch"] == opened["branch"], "the pull request's branch"
    [change] = retry["sets"]
    assert change["changed_files"] == ["a.py", "b.py", "c.py"]


async def test_a_run_over_several_repositories_continues_in_each_it_changed(
    factory: sessionmaker[Session], mirror: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    web, docs = "acme/web", "acme/docs"
    mirrors = {REPO: mirror}
    for repo in (web, docs):
        mirrors[repo] = mirror.parent / repo.partition("/")[2]
        _git(mirror, "clone", "-q", "--bare", str(mirror), str(mirrors[repo]))
    _attempts(
        monkeypatch,
        {f"{REPO}:a.py": "1\n", f"{web}:a.py": "1\n"},
        {f"{REPO}:b.py": "1\n", f"{docs}:b.py": "1\n"},
    )
    run_id, task_id = _seed(factory)
    with factory() as s:
        for repo in (web, docs):
            s.add(
                RepositoryConnection(
                    workspace_id=WS, repo_id=repo, name=repo, default_branch="main"
                )
            )
        s.get_one(Task, task_id).repo_targets = [
            {"repo": REPO, "base_branch": "main", "role": "primary"},
            {"repo": web, "base_branch": "main", "role": "secondary"},
            {"repo": docs, "base_branch": "main", "role": "secondary"},
        ]
        s.commit()
    first = await _attempt(factory, run_id, task_id, 0)
    _checked(factory, run_id, 0, repository=web)

    second = await _attempt(factory, run_id, task_id, 1)

    heads = [{e["repo"]: e["head_commit"] for e in a["repositories"]} for a in (first, second)]
    assert _git(mirror, "rev-parse", f"{heads[1][REPO]}^") == heads[0][REPO]
    assert heads[1][web] == heads[0][web], "kept, and still delivered"
    assert _git(mirrors[docs], "rev-parse", f"{heads[1][docs]}^") == heads[0][docs]
    assert [e["changed"] for e in second["repositories"]] == [True, True, True]
    assert [c["repo"] for c in second["sets"]] == [REPO, web, docs]


async def test_git_in_the_sandbox_of_a_retry_shows_both_attempts_commits(
    factory: sessionmaker[Session], mirror: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1069 with #1071: its own repository has the run's commits on the base they started
    from, also once the base moved on; so has the one its checks run in."""
    seen = "git log --format=%s main..HEAD; git diff --name-only main...HEAD; git status --short"
    work = tmp_path / "work"
    (work / ".scf").mkdir()
    (work / ".scf" / "policy.yaml").write_text(f"repo_id: app\ntests_command: {seen}\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "policy")
    _git(work, "push", "-q", str(mirror), "main")
    builders = _attempts(monkeypatch, {"health.py": "OK = 1\n"}, {"ready.py": "OK = 1\n"})
    run_id, task_id = _seed(factory)
    await _attempt(factory, run_id, task_id, 0)
    _checked(factory, run_id, 0)
    policy = f"repo_id: app\ntests_command: {seen}\ncommands:\n  seen: {seen}\n"
    (work / ".scf" / "policy.yaml").write_text(policy)
    _git(work, "commit", "-qam", "the base moves on")
    _git(work, "push", "-q", str(mirror), "main")
    scripted = agent_runner_module._scripted_client

    def looks_first() -> ScriptedModelClient:
        client = scripted()
        client._responses.insert(0, tool_response("run_tests"))
        return client

    monkeypatch.setattr(agent_runner_module, "_scripted_client", looks_first)
    second = await _attempt(factory, run_id, task_id, 1)

    looked = next(s for s in second["row"].steps if "exit 0" in (s.get("observation") or ""))
    assert looked["observation"].split() == ["exit", "0", "Change", "health.py", "health.py"]
    assert len(builders) == 2
    await asyncio.to_thread(
        temporal_services_module.run_checks_service(factory),
        RunChecksInput(
            workflow_run_id=run_id, workspace_id=WS, attempt=1, idempotency_key="checks-1"
        ),
    )
    with factory() as s:
        record = s.get_one(WorkflowRun, run_id).context["checks"][-1]
    [check] = [c for c in record["checks"] if c["id"] == "seen"]
    shown = ["Change ready.py", "Change health.py", "health.py", "ready.py"]
    assert check["output_tail"].splitlines() == shown


async def test_the_checks_judge_both_attempts_commits(
    factory: sessionmaker[Session], mirror: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first attempt's file is out of scope: a second commit does not hide it."""
    work = tmp_path / "work"
    (work / ".scf").mkdir()
    (work / ".scf" / "policy.yaml").write_text('repo_id: app\ncommands:\n  tests: "true"\n')
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "policy")
    _git(work, "push", "-q", str(mirror), "main")
    _attempts(monkeypatch, {"deploy.sh": "true\n"}, {"src/ready.py": "OK = 1\n"})
    run_id, task_id = _seed(factory)
    with factory() as s:
        s.get_one(Task, task_id).allowed_paths = ["src/**"]
        s.commit()
    await _attempt(factory, run_id, task_id, 0)
    _checked(factory, run_id, 0)
    second = await _attempt(factory, run_id, task_id, 1)

    checks = await asyncio.to_thread(
        temporal_services_module.run_checks_service(factory),
        RunChecksInput(
            workflow_run_id=run_id, workspace_id=WS, attempt=1, idempotency_key="checks-1"
        ),
    )

    assert not checks.results["scope"] and checks.results["tests"]
    with factory() as s:
        record = s.get_one(WorkflowRun, run_id).context["checks"][-1]
        assert record["head_commit"] == second["head_commit"]
        [scope] = [c for c in record["checks"] if c["id"] == "scope"]
        assert "deploy.sh" in scope["output_tail"] and "ready.py" not in scope["output_tail"]
