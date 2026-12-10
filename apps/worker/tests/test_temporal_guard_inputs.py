"""``scf.load_guard_inputs`` reads the execute preconditions from stored data (#250).

Owner decisions (2026-11-15): a repository target on the task is always required;
policy counts as loaded when the default branch's policy file parses, or when there
is none and the default policy applies; a skill profile and a knowledge sync are
required only when the workspace has configured them, and the run records which of
the two were not in use. Every test goes through ``build_activities`` with
``SCF_ALLOW_FAKE_ACTIVITIES`` unset.

Owner decision (2026-12-08, #272): a default branch that declares no check command
does not count as a loaded policy, and the run records ``no_checks_declared``, so the
run waits at the guard and runs no agent.
"""

from __future__ import annotations

import asyncio
import dataclasses
import subprocess
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from scf_db.base import Base
from scf_db.models import (
    KnowledgeSource,
    KnowledgeSyncRun,
    Project,
    RepositoryConnection,
    SkillProfile,
    Task,
    WorkflowRun,
    Workspace,
)
from scf_db.models.enums import KnowledgeSourceKind, RunStatus
from scf_worker import temporal_services
from scf_worker.temporal_main import build_activities
from scf_worker.temporal_services import guard_inputs_service
from scf_workflow.store import InMemoryWorkflowStore
from scf_workflow.temporal.activities import WorkflowActivities
from scf_workflow.temporal.engine import TemporalWorkflowEngine
from scf_workflow.temporal.payloads import (
    AgentRunResultDTO,
    ApprovalInput,
    GuardInputs,
    GuardInputsRequest,
)
from scf_workflow.temporal.worker import build_temporal_worker
from scf_workflow.temporal.workflows import FeatureWorkflow

WS = uuid.UUID("00000000-0000-0000-0000-0000000000a5")
REPO = "acme/app"
TARGETS = [{"repo": REPO, "base_branch": "main"}]
VALID_POLICY = 'repo_id: app\ncommands:\n  tests: "true"\nreview_rules:\n  min_approvals: 1\n'
#: A policy that parses but declares no check command (#272).
NO_CHECKS_POLICY = "repo_id: app\nreview_rules:\n  min_approvals: 1\n"
ALL_MET = {
    "repo_target_set": True,
    "policy_loaded": True,
    "skill_profile_set": True,
    "knowledge_synced": True,
}


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    engine.dispose()


@pytest.fixture
def mirrors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "mirrors"
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(root))
    for name in ("SCF_GITHUB_APP_ID", "SCF_GITHUB_INSTALLATION_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("SCF_ALLOW_FAKE_ACTIVITIES", raising=False)
    return root


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _mirror(mirrors: Path, tmp_path: Path, policy: str | None) -> Path:
    """A bare mirror of ``REPO`` whose default branch carries ``policy``, if any."""
    work = tmp_path / "work"
    work.mkdir()
    (work / "README.md").write_text("app\n")
    if policy is not None:
        (work / ".scf").mkdir()
        (work / ".scf" / "policy.yaml").write_text(policy)
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "init")
    mirror = mirrors / str(WS) / "acme" / "app"
    mirror.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(mirror))
    return mirror


def _seed(
    factory: sessionmaker[Session],
    *,
    repo_targets: list[dict[str, str]] | None = None,
    skill_profile: str | None = None,
    connected: bool = True,
) -> uuid.UUID:
    with factory() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.flush()
        if connected:
            s.add(RepositoryConnection(workspace_id=WS, repo_id=REPO, name=REPO))
        project = Project(workspace_id=WS, name="Core", key="CORE")
        s.add(project)
        s.flush()
        task = Task(
            workspace_id=WS,
            project_id=project.id,
            key="CORE-1",
            title="guarded",
            repo_targets=TARGETS if repo_targets is None else repo_targets,
            skill_profile=skill_profile,
        )
        s.add(task)
        s.flush()
        run = WorkflowRun(workspace_id=WS, task_id=task.id, engine_backend="temporal")
        s.add(run)
        s.commit()
        return run.id


async def _load(
    factory: sessionmaker[Session], run_id: uuid.UUID, phase: str = "execute"
) -> GuardInputs:
    activities = build_activities(factory)
    request = GuardInputsRequest(workflow_run_id=run_id, workspace_id=WS, phase=phase)
    result = await ActivityEnvironment().run(activities.load_guard_inputs, request)
    assert isinstance(result, GuardInputs)
    return result


async def _open_gate(factory: sessionmaker[Session], run_id: uuid.UUID, gate: str) -> str:
    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        task_id = run.task_id
    request = ApprovalInput(
        workflow_run_id=run_id,
        workspace_id=WS,
        task_id=task_id,
        gate=gate,
        summary=f"{gate} approval",
        idempotency_key=f"{run_id}:approval:{gate}",
    )
    return await ActivityEnvironment().run(build_activities(factory).create_approval, request)


def _context(factory: sessionmaker[Session], run_id: uuid.UUID, key: str) -> object:
    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        return run.context.get(key)


def _not_in_use(factory: sessionmaker[Session], run_id: uuid.UUID) -> object:
    return _context(factory, run_id, "preconditions_not_in_use")


def _policy_held(factory: sessionmaker[Session], run_id: uuid.UUID) -> object:
    return _context(factory, run_id, "policy_not_loaded")


async def test_a_parsing_policy_and_nothing_optional_configured_meets_every_precondition(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path
) -> None:
    _mirror(mirrors, tmp_path, VALID_POLICY)
    run_id = _seed(factory)

    guard = await _load(factory, run_id)

    assert guard.preconditions == ALL_MET
    assert _not_in_use(factory, run_id) == ["skill_profile_set", "knowledge_synced"]
    assert _policy_held(factory, run_id) is None


@pytest.mark.parametrize("policy", [None, NO_CHECKS_POLICY], ids=["no_file", "no_commands"])
async def test_a_default_branch_declaring_no_check_command_holds_the_run(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path, policy: str | None
) -> None:
    """#272: the default policy, or a file, with no command is not loaded, and says why."""
    _mirror(mirrors, tmp_path, policy)
    run_id = _seed(factory)

    guard = await _load(factory, run_id)

    assert guard.preconditions == ALL_MET | {"policy_loaded": False}
    assert _policy_held(factory, run_id) == "no_checks_declared"


@pytest.mark.parametrize("gate", ["spec", "plan"])
async def test_a_gate_opens_with_what_would_hold_the_run_recorded(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path, gate: str
) -> None:
    """#793: the person at the first gate can be told, not only the run after its last."""
    _mirror(mirrors, tmp_path, NO_CHECKS_POLICY)
    run_id = _seed(factory)

    await _open_gate(factory, run_id, gate)

    assert _policy_held(factory, run_id) == "no_checks_declared"
    assert _context(factory, run_id, "preconditions_unmet") == ["policy_loaded"]


@pytest.mark.parametrize("seconds", [0, 15], ids=["too_slow", "failing"])
async def test_a_gate_opens_when_what_would_hold_the_run_cannot_be_read(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, seconds: int
) -> None:
    def read(*_: object) -> None:
        time.sleep(0.05)
        raise RuntimeError("unreadable")

    monkeypatch.setattr(temporal_services, "_read_preconditions", read)
    monkeypatch.setattr(temporal_services, "_PRECONDITIONS_READ_SECONDS", seconds)
    run_id = _seed(factory)

    assert await _open_gate(factory, run_id, "spec")

    assert _context(factory, run_id, "preconditions_unmet") is None


async def test_the_pr_gate_reads_no_preconditions(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path
) -> None:
    _mirror(mirrors, tmp_path, NO_CHECKS_POLICY)
    run_id = _seed(factory)

    await _open_gate(factory, run_id, "pr")

    assert _context(factory, run_id, "preconditions_unmet") is None


async def test_a_policy_file_that_does_not_parse_is_not_loaded(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path
) -> None:
    _mirror(mirrors, tmp_path, "review_rules: [unclosed\n")
    run_id = _seed(factory)

    guard = await _load(factory, run_id)

    assert guard.preconditions == ALL_MET | {"policy_loaded": False}
    assert _policy_held(factory, run_id) == "policy_invalid"


async def test_a_task_without_a_repository_target_meets_neither_repo_precondition(
    factory: sessionmaker[Session], mirrors: Path
) -> None:
    run_id = _seed(factory, repo_targets=[])

    guard = await _load(factory, run_id)

    assert guard.preconditions == ALL_MET | {"repo_target_set": False, "policy_loaded": False}


async def test_a_repository_the_workspace_has_not_connected_is_not_a_target_and_not_fetched(
    factory: sessionmaker[Session], mirrors: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import scf_worker.temporal_services as services

    fetched: list[str] = []
    monkeypatch.setattr(
        services, "_policy_held", lambda _ws, repo, _run: fetched.append(repo) or None
    )
    run_id = _seed(factory, connected=False)

    guard = await _load(factory, run_id)

    assert guard.preconditions == ALL_MET | {"repo_target_set": False, "policy_loaded": False}
    assert fetched == [], "an unconnected repository is never fetched"


async def test_a_repository_with_no_mirror_and_no_credentials_has_no_readable_policy(
    factory: sessionmaker[Session], mirrors: Path
) -> None:
    run_id = _seed(factory)

    guard = await _load(factory, run_id)

    assert guard.preconditions == ALL_MET | {"policy_loaded": False}


async def test_a_configured_skill_profile_must_be_set_on_the_task(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path
) -> None:
    _mirror(mirrors, tmp_path, VALID_POLICY)
    run_id = _seed(factory)
    with factory() as s:
        s.add(SkillProfile(workspace_id=WS, name="backend-tdd"))
        s.commit()

    assert (await _load(factory, run_id)).preconditions["skill_profile_set"] is False
    assert _not_in_use(factory, run_id) == ["knowledge_synced"]

    with factory() as s:
        task = s.get(Task, s.get(WorkflowRun, run_id).task_id)  # type: ignore[union-attr]
        assert task is not None
        task.skill_profile = "backend-tdd"
        s.commit()

    assert (await _load(factory, run_id)).preconditions["skill_profile_set"] is True


async def test_configured_knowledge_must_have_synced(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path
) -> None:
    _mirror(mirrors, tmp_path, VALID_POLICY)
    run_id = _seed(factory)
    with factory() as s:
        source = KnowledgeSource(
            workspace_id=WS, kind=KnowledgeSourceKind.REPO, name="app", uri=REPO
        )
        s.add(source)
        s.commit()
        source_id = source.id

    assert (await _load(factory, run_id)).preconditions["knowledge_synced"] is False
    assert _not_in_use(factory, run_id) == ["skill_profile_set"]

    with factory() as s:
        row = s.get(KnowledgeSource, source_id)
        assert row is not None
        row.last_synced_at = datetime.now(UTC)
        s.commit()

    assert (await _load(factory, run_id)).preconditions["knowledge_synced"] is True


async def test_a_source_whose_syncs_fail_is_a_warning_and_holds_nothing(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path
) -> None:
    """#830: one source that cannot sync stopped every run of the workspace."""
    _mirror(mirrors, tmp_path, VALID_POLICY)
    run_id = _seed(factory)

    def sync(source: KnowledgeSource, status: RunStatus) -> KnowledgeSyncRun:
        sync_run = KnowledgeSyncRun(workspace_id=WS, knowledge_source_id=source.id, status=status)
        s.add(sync_run)
        s.commit()
        return sync_run

    with factory() as s:
        broken, fresh = (
            KnowledgeSource(workspace_id=WS, kind=KnowledgeSourceKind.REPO, name=name, uri=name)
            for name in ("broken", "fresh")
        )
        s.add_all([broken, fresh])
        s.commit()
        sync(broken, RunStatus.FAILED)
        first = sync(fresh, RunStatus.RUNNING)
        sync(fresh, RunStatus.FAILED)  # refused: the first one still runs

        assert (await _load(factory, run_id)).preconditions["knowledge_synced"] is False
        assert _context(factory, run_id, "knowledge_failed") == ["broken"]

        first.status = RunStatus.SUCCEEDED
        fresh.last_synced_at = datetime.now(UTC)
        s.commit()

    assert (await _load(factory, run_id)).preconditions["knowledge_synced"] is True
    assert _context(factory, run_id, "knowledge_failed") == ["broken"]


async def test_the_plan_phase_requires_the_plan_gate(
    factory: sessionmaker[Session], mirrors: Path
) -> None:
    run_id = _seed(factory)

    assert (await _load(factory, run_id, phase="plan")).plan_required is True


async def test_a_run_outside_the_workspace_is_refused(
    factory: sessionmaker[Session], mirrors: Path
) -> None:
    _seed(factory)

    with pytest.raises(ApplicationError) as caught:
        await _load(factory, uuid.uuid4())

    assert caught.value.type == "WorkflowRunNotFound"
    assert caught.value.non_retryable is True


@pytest.fixture
async def time_skip_env() -> AsyncIterator[Any]:
    """As ``packages/workflow-engine/tests/temporal/conftest.py``."""
    from temporalio.contrib.pydantic import pydantic_data_converter
    from temporalio.testing import WorkflowEnvironment

    from scf_workflow.temporal.testing import TEST_SERVER_VERSION

    try:
        env = await WorkflowEnvironment.start_time_skipping(
            data_converter=pydantic_data_converter,
            test_server_download_version=TEST_SERVER_VERSION,
        )
    except Exception as exc:  # pragma: no cover - offline sandbox
        pytest.skip(f"PARKED: Temporal test server unavailable: {exc}")
    try:
        yield env
    finally:
        await env.shutdown()


async def _wait_awaiting(handle: Any, event: str) -> None:
    last: list[str] = []
    for _ in range(300):
        last = await handle.query(FeatureWorkflow.awaiting)
        if event in last:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"workflow never awaited {event!r}; last={last}")


async def test_a_run_with_no_check_command_declared_waits_at_the_guard_and_runs_no_agent(
    factory: sessionmaker[Session], mirrors: Path, tmp_path: Path, time_skip_env: Any
) -> None:
    """#272 criteria 1 and 2: the durable run, guarded by this service, re-polls the
    guard past its approvals and runs zero agent runs; the reason is recorded."""
    _mirror(mirrors, tmp_path, NO_CHECKS_POLICY)
    run_id = _seed(factory)
    guard = guard_inputs_service(factory)
    executes: list[GuardInputs] = []
    agent_calls: list[Any] = []

    def load(req: GuardInputsRequest) -> GuardInputs:
        if req.phase == "admission":  # the check was still declared when the run began (#609)
            return GuardInputs()
        # The engine's run lives in its own store; the guard reads the seeded run.
        inputs = guard(dataclasses.replace(req, workflow_run_id=run_id))
        if req.phase == "execute":
            executes.append(inputs)
        return inputs

    def agent(inp: Any) -> AgentRunResultDTO:
        agent_calls.append(inp)
        return AgentRunResultDTO(agent_run_id=uuid.uuid4(), status="succeeded")

    store = InMemoryWorkflowStore()
    activities = WorkflowActivities(
        store=store, guard_inputs_fn=load, run_agent_fn=agent, allow_fakes=True
    )
    queue = "scf-272-guard"
    engine = TemporalWorkflowEngine(
        workspace_id=WS, store=store, client=time_skip_env.client, task_queue=queue
    )
    async with build_temporal_worker(time_skip_env.client, activities, task_queue=queue):
        run = await engine.astart(uuid.uuid4())
        assert run.id is not None
        handle: Any = engine.workflow_handle(run.id)
        await _wait_awaiting(handle, "spec_approved_by_human")
        await engine.atransition(run.id, "spec_approved_by_human")
        await _wait_awaiting(handle, "plan_approved_by_human")
        await engine.atransition(run.id, "plan_approved_by_human")
        await time_skip_env.sleep(3600)  # an hour of durable re-polls at the guard
        for _ in range(300):
            if len(executes) >= 2:
                break
            await asyncio.sleep(0.02)

        assert len(executes) >= 2, "the run re-polls the guard rather than going on"
        assert all(not g.preconditions["policy_loaded"] for g in executes)
        assert agent_calls == [], "no agent runs while no check command is declared"
        assert engine.get_run(run.id).current_state == "task_ready"
        assert _policy_held(factory, run_id) == "no_checks_declared"
        await handle.signal("cancel_run", "test over")
