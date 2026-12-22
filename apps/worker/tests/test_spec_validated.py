"""``spec_validated`` comes from the gate's recorded criterion proof on the head commit (#392).

The merge guard reads the spec from the spec engine (#820) and the proof the spec's
runs recorded (#384). Through ``build_activities`` with ``SCF_ALLOW_FAKE_ACTIVITIES``
unset; CI reads green, so only the spec decides.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker
from temporalio.testing import ActivityEnvironment

import scf_worker.temporal_services as services
from scf_api.routers.spec import SpecEngineRegistry
from scf_api.services.projection_service import read_spec, spec_criteria
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    ApprovalRequest,
    Project,
    SpecVersion,
    Task,
    WorkflowRun,
    Workspace,
)
from scf_db.models.enums import ApprovalGate, ApprovalStatus, RunStatus, TaskStatus
from scf_integrations.code_hosts.github import check_runs_verdict
from scf_worker.temporal_main import build_activities
from scf_workflow.temporal.payloads import GuardInputsRequest, RunChecksInput

WS = uuid.UUID("00000000-0000-0000-0000-000000000392")
REPO = "acme/app"
HEAD = "392a000000000000000000000000000000000000"
OTHER = "392b000000000000000000000000000000000000"
CRITERIA = ["AC-1", "AC-2"]

ApprovedSpec = Callable[[uuid.UUID, list[str]], uuid.UUID]


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    monkeypatch.delenv("SCF_ALLOW_FAKE_ACTIVITIES", raising=False)
    monkeypatch.setattr(
        services,
        "commit_ci",
        lambda *a, **kw: check_runs_verdict(
            [{"name": "tests", "status": "completed", "conclusion": "success"}]
        ),
    )
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    engine.dispose()


@pytest.fixture
def spec_id(approved_spec: ApprovedSpec) -> uuid.UUID:
    """An approved spec with the two criteria, in the workspace's spec engine."""
    return approved_spec(WS, CRITERIA)


def _seed(
    factory: sessionmaker[Session],
    spec_id: uuid.UUID | None = None,
    *,
    criteria: list[Any] | None = None,
    workspace: uuid.UUID = WS,
) -> uuid.UUID:
    """A run whose builder committed ``HEAD``, for a task with the spec ``spec_id``."""
    with factory() as s:
        s.add(Workspace(id=workspace, name="Acme", slug=workspace.hex))
        s.flush()
        project = Project(workspace_id=workspace, name="Core", key="CORE")
        s.add(project)
        s.flush()
        task = Task(
            workspace_id=workspace,
            project_id=project.id,
            key="CORE-392",
            title="Health",
            repo_targets=[{"repo": REPO, "base_branch": "main"}],
            acceptance_criteria=criteria or [],
            spec_id=spec_id,
        )
        s.add(task)
        s.flush()
        run = WorkflowRun(workspace_id=workspace, task_id=task.id, engine_backend="temporal")
        s.add(run)
        s.flush()
        s.add(
            AgentRun(
                workspace_id=workspace,
                workflow_run_id=run.id,
                task_id=task.id,
                inputs={},
                status=RunStatus.SUCCEEDED,
                output={"artifacts": {"branch": "scf/run", "head_commit": HEAD}},
            )
        )
        s.commit()
        return run.id


def _prove(
    factory: sessionmaker[Session],
    run_id: uuid.UUID,
    verdicts: dict[str, str],
    *,
    head: str = HEAD,
    attempt: int = 0,
    workspace: uuid.UUID = WS,
) -> None:
    """The run records its proof, as ``scf.run_checks`` does (#384)."""
    inp = RunChecksInput(
        workflow_run_id=run_id,
        workspace_id=workspace,
        attempt=attempt,
        idempotency_key=f"c{attempt}",
    )
    criteria = [
        {"id": cid, "kind": "change", "tests": [f"tests/test_{cid}.py"], "verdict": verdict}
        for cid, verdict in verdicts.items()
    ]
    facts = {"spec_version": 0}
    services._record_checks(factory, inp, head=head, runs=[], criteria=criteria, facts=facts)


async def _merge(factory: sessionmaker[Session], run_id: uuid.UUID) -> tuple[bool, str]:
    req = GuardInputsRequest(workflow_run_id=run_id, workspace_id=WS, phase="merge")
    result = await ActivityEnvironment().run(build_activities(factory).load_guard_inputs, req)
    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        recorded = run.context["merge_guard"]
    assert recorded["spec_validated"] is result.spec_validated
    return result.spec_validated, recorded["spec_source"]


def _cells(factory: sessionmaker[Session], spec_id: uuid.UUID) -> dict[str, str]:
    with factory() as s:
        manifest, version = read_spec(s, WS, spec_id)
    cells = spec_criteria(factory, WS, spec_id, manifest, version)
    return {cell.criterion_id: cell.status.value for cell in cells}


def _new_spec_version(factory: sessionmaker[Session], spec_id: uuid.UUID) -> None:
    with factory() as s:
        s.add(
            SpecVersion(
                workspace_id=WS,
                spec_id=spec_id,
                spec_key="SPEC-1",
                version_number=1,
                name="Health",
                status="approved",
                spec_md="",
                manifest_yaml="",
            )
        )
        s.commit()


def _approve_pr(factory: sessionmaker[Session], run_id: uuid.UUID) -> None:
    with factory() as s:
        s.add(
            ApprovalRequest(
                workspace_id=WS,
                workflow_run_id=run_id,
                gate=ApprovalGate.PR,
                status=ApprovalStatus.APPROVED,
                decided_by_id=uuid.uuid4(),
            )
        )
        s.commit()


# Criteria 1 and 2: the recorded proof decides each criterion's status.


async def test_a_proof_of_every_criterion_on_the_head_commit_validates_the_spec(
    factory: sessionmaker[Session], spec_id: uuid.UUID
) -> None:
    run_id = _seed(factory, spec_id)

    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "proven"})

    assert await _merge(factory, run_id) == (True, "spec_rollup")


async def test_a_criterion_is_uncovered_validated_failed_or_stale_from_the_proof(
    factory: sessionmaker[Session], spec_id: uuid.UUID
) -> None:
    run_id = _seed(factory, spec_id)
    assert _cells(factory, spec_id) == {"AC-1": "uncovered", "AC-2": "uncovered"}

    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "unproven"})
    assert _cells(factory, spec_id) == {"AC-1": "validated", "AC-2": "failed"}

    _prove(factory, run_id, {"AC-1": "unproven", "AC-2": "proven"}, attempt=1)
    assert _cells(factory, spec_id) == {"AC-1": "failed", "AC-2": "validated"}  # the latest proof

    _new_spec_version(factory, spec_id)
    assert _cells(factory, spec_id) == {"AC-1": "failed", "AC-2": "stale"}


async def test_another_workspaces_proof_for_the_same_spec_key_proves_nothing_here(
    factory: sessionmaker[Session], spec_id: uuid.UUID, approved_spec: ApprovedSpec
) -> None:
    """A spec's id comes from its key, so each workspace's SPEC-1 has the same one."""
    other = uuid.uuid4()
    assert approved_spec(other, CRITERIA) == spec_id
    run_id = _seed(factory, spec_id)
    other_run = _seed(factory, spec_id, workspace=other)

    _prove(factory, other_run, {"AC-1": "proven", "AC-2": "proven"}, workspace=other)

    assert await _merge(factory, run_id) == (False, "spec_rollup: not validated: AC-1, AC-2")


# #828: a run proves the criteria its own task carries, from the approved spec.

AC1, AC2 = {"id": "AC-1", "text": "AC-1"}, {"id": "AC-2", "text": "AC-2"}


def _sibling(factory: sessionmaker[Session], run_id: uuid.UUID, **task: Any) -> uuid.UUID:
    """Another task of the same spec, with a run of its own."""
    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        first = s.get(Task, run.task_id)
        assert first is not None
        other = Task(
            workspace_id=WS,
            project_id=first.project_id,
            key="CORE-393",
            title="Version",
            spec_id=first.spec_id,
            **task,
        )
        s.add(other)
        s.flush()
        other_run = WorkflowRun(workspace_id=WS, task_id=other.id, engine_backend="temporal")
        s.add(other_run)
        s.commit()
        return other_run.id


async def test_a_task_merges_on_its_own_criteria_while_the_dashboard_shows_the_rest(
    factory: sessionmaker[Session], spec_id: uuid.UUID
) -> None:
    run_id = _seed(factory, spec_id, criteria=[AC1])
    _sibling(factory, run_id, acceptance_criteria=[AC2])
    _prove(factory, run_id, {"AC-1": "proven"})

    assert await _merge(factory, run_id) == (True, "spec_rollup")
    assert _cells(factory, spec_id) == {"AC-1": "validated", "AC-2": "uncovered"}


async def test_a_criterion_two_tasks_share_is_each_runs_own_to_prove(
    factory: sessionmaker[Session], spec_id: uuid.UUID
) -> None:
    run_id = _seed(factory, spec_id, criteria=[AC1])
    other = _sibling(factory, run_id, acceptance_criteria=[AC1, AC2])
    _prove(factory, other, {"AC-1": "proven", "AC-2": "proven"}, head=OTHER)

    assert await _merge(factory, run_id) == (False, "spec_rollup: proven on another commit: AC-1")

    _prove(factory, run_id, {"AC-1": "proven"})

    assert await _merge(factory, run_id) == (True, "spec_rollup")


async def test_a_criterion_no_open_task_carries_is_reported_and_holds_nothing(
    factory: sessionmaker[Session], spec_id: uuid.UUID
) -> None:
    run_id = _seed(factory, spec_id, criteria=[AC1])
    _sibling(factory, run_id, acceptance_criteria=[AC2], status=TaskStatus.CANCELLED)
    _prove(factory, run_id, {"AC-1": "unproven"})
    assert await _merge(factory, run_id) == (
        False,
        "spec_rollup: not validated: AC-1; carried by no task: AC-2",
    )

    _prove(factory, run_id, {"AC-1": "proven"}, attempt=1)
    assert await _merge(factory, run_id) == (True, "spec_rollup; carried by no task: AC-2")


@pytest.mark.parametrize(
    "criterion",
    [{"id": "AC-9", "text": "AC-9"}, {"id": "AC-1", "text": "anything goes"}],
)
async def test_a_criterion_that_is_not_the_approved_specs_refuses_the_merge(
    factory: sessionmaker[Session], spec_id: uuid.UUID, criterion: dict[str, str]
) -> None:
    run_id = _seed(factory, spec_id, criteria=[criterion])
    _sibling(factory, run_id, acceptance_criteria=[AC1, AC2])
    _prove(factory, run_id, {criterion["id"]: "proven"})

    assert await _merge(factory, run_id) == (
        False,
        f"spec_rollup: not in the approved spec: {criterion['id']}",
    )


async def test_a_run_started_with_other_wording_does_not_prove_the_specs_criterion(
    factory: sessionmaker[Session], spec_id: uuid.UUID
) -> None:
    run_id = _seed(factory, spec_id, criteria=[AC1, AC2])
    with factory() as s:
        builder = s.query(AgentRun).one()
        builder.inputs = {"acceptance_criteria": [AC1, {"id": "AC-2", "text": "anything goes"}]}
        s.commit()
    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "proven"})

    assert await _merge(factory, run_id) == (
        False,
        "spec_rollup: not in the approved spec: AC-2",
    )


# #820: a spec that is unapproved, missing or unreadable never validates.


async def test_a_spec_no_longer_approved_is_not_validated(
    factory: sessionmaker[Session], spec_id: uuid.UUID, specs: SpecEngineRegistry
) -> None:
    run_id = _seed(factory, spec_id)
    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "proven"})
    engine = specs.for_workspace(WS)
    engine.edit_manifest(engine.read_manifest(spec_id).model_copy(update={"name": "Edited"}))

    assert await _merge(factory, run_id) == (
        False,
        "spec_rollup: not approved: the spec is draft",
    )


async def test_a_spec_only_another_workspace_holds_is_not_validated(
    factory: sessionmaker[Session], approved_spec: ApprovedSpec
) -> None:
    run_id = _seed(factory, approved_spec(uuid.uuid4(), CRITERIA))
    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "proven"})

    assert await _merge(factory, run_id) == (False, "spec_unreadable: SpecNotFoundError")


# Criterion 3: only a proof of every criterion on the run's head commit validates.


async def test_a_proof_on_another_commit_does_not_validate_and_the_reason_says_so(
    factory: sessionmaker[Session], spec_id: uuid.UUID
) -> None:
    run_id = _seed(factory, spec_id)
    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "proven"}, head=OTHER)

    assert await _merge(factory, run_id) == (
        False,
        "spec_rollup: proven on another commit: AC-1, AC-2",
    )


async def test_an_unproven_or_stale_criterion_is_not_validated(
    factory: sessionmaker[Session], spec_id: uuid.UUID
) -> None:
    run_id = _seed(factory, spec_id)
    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "unproven"})

    assert await _merge(factory, run_id) == (False, "spec_rollup: not validated: AC-2")

    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "proven"}, attempt=1)
    _new_spec_version(factory, spec_id)  # the spec changed after the proof

    assert await _merge(factory, run_id) == (False, "spec_rollup: stale: AC-1, AC-2")


async def test_a_store_error_leaves_the_spec_not_validated_with_the_reason(
    factory: sessionmaker[Session], spec_id: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = _seed(factory, spec_id)
    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "proven"})

    def unreadable(*_: object) -> None:
        raise ConnectionError("store down")

    monkeypatch.setattr(services, "read_spec", unreadable)

    assert await _merge(factory, run_id) == (False, "spec_unreadable: ConnectionError")


# Criterion 4: a task with no spec but with criteria answers from the run's own proof.


async def test_a_task_with_criteria_and_no_spec_needs_its_own_proof(
    factory: sessionmaker[Session],
) -> None:
    run_id = _seed(factory, criteria=[{"id": "AC-1", "text": "ok"}])

    assert await _merge(factory, run_id) == (
        False,
        "task_criteria: no criterion proof on the head commit",
    )

    _prove(factory, run_id, {"AC-1": "unproven"})
    assert await _merge(factory, run_id) == (False, "task_criteria: unproven: AC-1")

    _prove(factory, run_id, {"AC-1": "proven"}, attempt=1)
    assert await _merge(factory, run_id) == (True, "task_criteria")


async def test_only_a_task_with_no_spec_and_no_criteria_is_no_spec(
    factory: sessionmaker[Session],
) -> None:
    run_id = _seed(factory)

    assert await _merge(factory, run_id) == (True, "no_spec")


# Criterion 5: a person criterion counts once a person approved it.


async def test_a_person_criterion_waits_for_a_persons_approval(
    factory: sessionmaker[Session], spec_id: uuid.UUID
) -> None:
    run_id = _seed(factory, spec_id)
    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "waiting_for_person"})

    assert _cells(factory, spec_id)["AC-2"] == "uncovered"  # no gate proof
    assert await _merge(factory, run_id) == (False, "spec_rollup: waiting for a person: AC-2")

    _approve_pr(factory, run_id)

    assert await _merge(factory, run_id) == (True, "spec_rollup")

    _new_spec_version(factory, spec_id)  # the person approved the criteria as they were

    assert await _merge(factory, run_id) == (False, "spec_rollup: stale: AC-1, AC-2")


async def test_a_person_criterion_of_a_task_without_a_spec_waits_too(
    factory: sessionmaker[Session],
) -> None:
    run_id = _seed(factory, criteria=[{"id": "AC-1", "text": "looks right"}])
    _prove(factory, run_id, {"AC-1": "waiting_for_person"})

    assert await _merge(factory, run_id) == (False, "task_criteria: waiting for a person: AC-1")

    _approve_pr(factory, run_id)

    assert await _merge(factory, run_id) == (True, "task_criteria")
