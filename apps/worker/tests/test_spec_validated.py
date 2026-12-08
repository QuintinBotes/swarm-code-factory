"""``spec_validated`` comes from the gate's recorded criterion proof on the head commit (#392).

The worker writes the spec's traceability rollup when a run records its proof (#384),
and the merge guard reads it. Through ``build_activities`` with
``FORGE_ALLOW_FAKE_ACTIVITIES`` unset; CI reads green, so only the spec decides.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from temporalio.testing import ActivityEnvironment

import scf_db.models.traceability as traceability_models
import scf_worker.temporal_services as services
from scf_api.services.projection_service import SqlAlchemySpecSource, refresh_spec_projection
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    ApprovalRequest,
    Project,
    SpecVersion,
    Task,
    TraceabilityCriterionLink,
    TraceabilitySpecRollup,
    WorkflowRun,
    Workspace,
)
from scf_db.models.enums import ApprovalGate, ApprovalStatus, RunStatus, SpecStatus
from scf_db.models.planning import SpecDocument
from scf_integrations.code_hosts.github import check_runs_verdict
from scf_worker.temporal_main import build_activities
from scf_workflow.temporal.payloads import GuardInputsRequest, RunChecksInput

WS = uuid.UUID("00000000-0000-0000-0000-000000000392")
REPO = "acme/app"
HEAD = "392a000000000000000000000000000000000000"
OTHER = "392b000000000000000000000000000000000000"
CRITERIA = [
    {"id": "AC-1", "text": "health is ok", "req_refs": ["R1"]},
    {"id": "AC-2", "text": "ready is ok", "req_refs": ["R1"]},
]


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    monkeypatch.delenv("FORGE_ALLOW_FAKE_ACTIVITIES", raising=False)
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


def _seed(
    factory: sessionmaker[Session], *, spec: bool = True, criteria: list[Any] | None = None
) -> tuple[uuid.UUID, uuid.UUID | None]:
    """``(workflow run, spec)``: a run whose builder committed ``HEAD``."""
    with factory() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.flush()
        project = Project(workspace_id=WS, name="Core", key="CORE")
        s.add(project)
        s.flush()
        task = Task(
            workspace_id=WS,
            project_id=project.id,
            key="CORE-392",
            title="Health",
            repo_targets=[{"repo": REPO, "base_branch": "main"}],
            acceptance_criteria=criteria or [],
        )
        s.add(task)
        s.flush()
        spec_id = None
        if spec:
            document = SpecDocument(
                workspace_id=WS,
                project_id=project.id,
                spec_key="SPEC-392",
                name="Health",
                status=SpecStatus.APPROVED,
                requirements=[{"id": "R1", "text": "health"}],
                acceptance_criteria=CRITERIA,
            )
            s.add(document)
            s.flush()
            task.spec_id = spec_id = document.id
        run = WorkflowRun(workspace_id=WS, task_id=task.id, engine_backend="temporal")
        s.add(run)
        s.flush()
        s.add(
            AgentRun(
                workspace_id=WS,
                workflow_run_id=run.id,
                task_id=task.id,
                inputs={},
                status=RunStatus.SUCCEEDED,
                output={"artifacts": {"branch": "scf/run", "head_commit": HEAD}},
            )
        )
        s.commit()
        return run.id, spec_id


def _prove(
    factory: sessionmaker[Session],
    run_id: uuid.UUID,
    verdicts: dict[str, str],
    *,
    head: str = HEAD,
    attempt: int = 0,
) -> None:
    """The run records its proof, as ``forge.run_checks`` does (#384)."""
    inp = RunChecksInput(
        workflow_run_id=run_id, workspace_id=WS, attempt=attempt, idempotency_key=f"c{attempt}"
    )
    criteria = [
        {"id": cid, "kind": "change", "tests": [f"tests/test_{cid}.py"], "verdict": verdict}
        for cid, verdict in verdicts.items()
    ]
    services._record_checks(factory, inp, head=head, runs=[], criteria=criteria)


async def _merge(factory: sessionmaker[Session], run_id: uuid.UUID) -> tuple[bool, str]:
    req = GuardInputsRequest(workflow_run_id=run_id, workspace_id=WS, phase="merge")
    result = await ActivityEnvironment().run(build_activities(factory).load_guard_inputs, req)
    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        recorded = run.context["merge_guard"]
    assert recorded["spec_validated"] is result.spec_validated
    return result.spec_validated, recorded["spec_source"]


def _cells(factory: sessionmaker[Session]) -> dict[str, str]:
    with factory() as s:
        return {
            link.criterion_ext_id: link.status
            for link in s.scalars(select(TraceabilityCriterionLink))
        }


def _new_spec_version(factory: sessionmaker[Session], spec_id: uuid.UUID) -> None:
    with factory() as s:
        s.add(
            SpecVersion(
                workspace_id=WS,
                spec_id=spec_id,
                spec_key="SPEC-392",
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


# Criterion 1: the proof is recorded for the task's spec, and its rollup refreshed.


async def test_recording_the_proof_writes_the_specs_rollup_on_the_head_commit(
    factory: sessionmaker[Session],
) -> None:
    run_id, spec_id = _seed(factory)

    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "proven"})

    with factory() as s:
        rollup = s.scalars(select(TraceabilitySpecRollup)).one()
        assert (rollup.spec_id, rollup.validation_status) == (spec_id, "passing")
        links = list(s.scalars(select(TraceabilityCriterionLink)))
        assert {tuple(link.diff_refs) for link in links} == {(HEAD,)}
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        assert run.context["checks"][0]["spec_version"] == 0
    assert await _merge(factory, run_id) == (True, "spec_rollup")


# Criterion 2: each cell's status.


async def test_a_cell_is_validated_claimed_failed_or_stale_from_the_proof(
    factory: sessionmaker[Session],
) -> None:
    run_id, spec_id = _seed(factory)
    assert spec_id is not None

    refresh_spec_projection(factory, spec_id)
    assert _cells(factory) == {"AC-1": "claimed", "AC-2": "claimed"}  # a test reference only

    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "unproven"})
    assert _cells(factory) == {"AC-1": "validated", "AC-2": "failed"}

    _prove(factory, run_id, {"AC-1": "unproven", "AC-2": "proven"}, attempt=1)
    assert _cells(factory) == {"AC-1": "failed", "AC-2": "validated"}  # the latest proof

    _new_spec_version(factory, spec_id)
    refresh_spec_projection(factory, spec_id)
    assert _cells(factory) == {"AC-1": "failed", "AC-2": "stale"}


# Criterion 3: only a proof of every criterion on the run's head commit validates.


async def test_a_proof_on_another_commit_does_not_validate_and_the_reason_says_so(
    factory: sessionmaker[Session],
) -> None:
    run_id, _ = _seed(factory)
    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "proven"}, head=OTHER)

    assert await _merge(factory, run_id) == (
        False,
        "spec_rollup: proven on another commit: AC-1, AC-2",
    )


async def test_an_unproven_or_stale_criterion_is_not_validated(
    factory: sessionmaker[Session],
) -> None:
    run_id, spec_id = _seed(factory)
    assert spec_id is not None
    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "unproven"})

    assert await _merge(factory, run_id) == (False, "spec_rollup: not validated: AC-2")

    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "proven"}, attempt=1)
    _new_spec_version(factory, spec_id)  # the spec changed after the proof

    assert await _merge(factory, run_id) == (False, "spec_rollup: stale: AC-1, AC-2")


async def test_a_store_error_leaves_the_spec_not_validated_with_the_reason(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, _ = _seed(factory)
    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "proven"})

    def unreadable(self: object, spec_id: str) -> None:
        raise ConnectionError("store down")

    monkeypatch.setattr(SqlAlchemySpecSource, "load_manifest", unreadable)

    assert await _merge(factory, run_id) == (False, "spec_unreadable: ConnectionError")


# Criterion 4: a task with no spec but with criteria answers from the run's own proof.


async def test_a_task_with_criteria_and_no_spec_needs_its_own_proof(
    factory: sessionmaker[Session],
) -> None:
    run_id, _ = _seed(factory, spec=False, criteria=[{"id": "AC-1", "text": "ok"}])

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
    run_id, _ = _seed(factory, spec=False)

    assert await _merge(factory, run_id) == (True, "no_spec")


# Criterion 5: a person criterion counts once a person approved it.


async def test_a_person_criterion_waits_for_a_persons_approval(
    factory: sessionmaker[Session],
) -> None:
    run_id, _ = _seed(factory)
    _prove(factory, run_id, {"AC-1": "proven", "AC-2": "waiting_for_person"})

    assert _cells(factory)["AC-2"] == "claimed"  # no gate proof
    assert await _merge(factory, run_id) == (False, "spec_rollup: waiting for a person: AC-2")

    _approve_pr(factory, run_id)

    assert await _merge(factory, run_id) == (True, "spec_rollup")


async def test_a_person_criterion_of_a_task_without_a_spec_waits_too(
    factory: sessionmaker[Session],
) -> None:
    run_id, _ = _seed(factory, spec=False, criteria=[{"id": "AC-1", "text": "looks right"}])
    _prove(factory, run_id, {"AC-1": "waiting_for_person"})

    assert await _merge(factory, run_id) == (False, "task_criteria: waiting for a person: AC-1")

    _approve_pr(factory, run_id)

    assert await _merge(factory, run_id) == (True, "task_criteria")


# Criterion 6: the model says the merge guard reads the rollup.


def test_the_traceability_model_says_the_merge_guard_reads_it() -> None:
    doc = traceability_models.__doc__ or ""
    assert "merge" in doc and "guard reads them" in doc
    assert "never consult" not in doc
