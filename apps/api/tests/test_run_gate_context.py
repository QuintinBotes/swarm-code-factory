"""What a run's spec, plan and pr gates show the person deciding them (#723).

A governed run driven to each gate over HTTP on hermetic SQLite, with the real approval
service and its registered providers.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.services.approval_service import build_gate_registry, get_approval_service
from scf_api.services.spec_version_service import record_version
from scf_api.services.workflow_engine import select_workflow_engine
from scf_approval import ApprovalAuthorizer, ApprovalService, InMemoryApprovalRepository
from scf_approval.audit import RecordingAuditSink
from scf_approval.models import GateType
from scf_approval.providers import InMemoryGrantStore
from scf_contracts import RiskClass, SpecManifest, UserRole
from scf_contracts.run_context import CHECKS_KEY, CRITERIA_KEY, PLAN_KEY, PULL_REQUEST_KEY
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    Project,
    RiskClassification,
    Task,
    WorkflowRun,
    Workspace,
)
from scf_spec import spec_id_for_key

WS = uuid.UUID("00000000-0000-0000-0000-0000000000d1")
RIVAL = uuid.UUID("00000000-0000-0000-0000-0000000000d2")

TO_SPEC = ("generate_spec_draft", "gather_clarifications", "submit_spec_for_review")
TO_PLAN = ("generate_plan", "submit_plan_for_review")

#: A task as a person files one, with everything the gate has to show.
ASKED: dict[str, Any] = {
    "description": "Show the version in the footer, so support can ask for it.",
    "acceptance_criteria": [{"id": "AC-1", "text": "The footer shows the version"}],
    "repo_targets": [{"repo": "acme/app", "base_branch": "release"}],
    "allowed_paths": ["src/footer/**"],
    "allowed_actions": ["write_file"],
    "restricted_actions": ["deploy"],
}


class Gates:
    """One database, one approval service, and an app per workspace's member."""

    def __init__(self) -> None:
        engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        Base.metadata.create_all(engine)
        self.factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
        self.audit = RecordingAuditSink()
        self.approvals = ApprovalService(
            InMemoryApprovalRepository(),
            build_gate_registry(InMemoryGrantStore(), engine_factory=self._engine_for),
            ApprovalAuthorizer(),
            audit=self.audit,
        )
        with self.factory() as s:
            s.add_all(
                [Workspace(id=WS, name="A", slug="a"), Workspace(id=RIVAL, name="B", slug="b")]
            )
            s.commit()

    @contextmanager
    def _engine_for(self, workspace_id: uuid.UUID) -> Iterator[object]:
        with self.factory() as session:
            yield select_workflow_engine(session=session, workspace_id=workspace_id)
            session.commit()

    def client(self, workspace_id: uuid.UUID = WS) -> TestClient:
        app = create_app()

        def _get_db() -> Iterator[Session]:
            with self.factory() as session:
                yield session

        app.dependency_overrides[get_db] = _get_db
        app.dependency_overrides[get_approval_service] = lambda: self.approvals
        app.dependency_overrides[get_current_principal] = lambda: Principal(
            user_id=uuid.uuid4(),
            workspace_id=workspace_id,
            role=UserRole.MEMBER,
            email="member@acme.test",
            auth_method="test",
            scopes=["*"],
        )
        return TestClient(app)

    def task(self, workspace_id: uuid.UUID = WS, **fields: Any) -> uuid.UUID:
        with self.factory() as s:
            project = Project(workspace_id=workspace_id, name="P", key=f"P{uuid.uuid4().hex[:4]}")
            s.add(project)
            s.flush()
            task = Task(
                workspace_id=workspace_id,
                project_id=project.id,
                title="Show the version",
                **{"key": f"T-{uuid.uuid4().hex[:6]}", **fields},
            )
            s.add(task)
            s.commit()
            return task.id

    def start(self, task_id: uuid.UUID, *events: str, workspace_id: uuid.UUID = WS) -> uuid.UUID:
        client = self.client(workspace_id)
        resp = client.post("/workflow/runs", json={"task_id": str(task_id)})
        assert resp.status_code == 201, resp.text
        run_id = resp.json()["id"]
        for event in events:
            resp = client.post(f"/workflow/runs/{run_id}/transition", json={"event": event})
            assert resp.status_code == 200, f"{event}: {resp.text}"
        return uuid.UUID(run_id)

    def request(
        self,
        gate: GateType,
        *,
        workspace_id: uuid.UUID = WS,
        run_id: uuid.UUID | None = None,
        task_id: uuid.UUID | None = None,
        gate_payload: dict[str, Any] | None = None,
    ) -> uuid.UUID:
        """A gate's request on its own, for what no run over HTTP gets to."""
        request = asyncio.run(
            self.approvals.create(
                workspace_id=workspace_id,
                gate_type=gate,
                subject_type="workflow_run",
                subject_id=run_id or uuid.uuid4(),
                workflow_run_id=run_id,
                task_id=task_id,
                title="Show the version",
                requested_actor="agent:1",
                gate_payload=gate_payload or {},
            )
        )
        return request.id

    def context(self, approval_id: uuid.UUID, workspace_id: uuid.UUID = WS) -> dict[str, Any]:
        resp = self.client(workspace_id).get(f"/approvals/{approval_id}/context")
        assert resp.status_code == 200, resp.text
        return resp.json()


@pytest.fixture
def gates() -> Gates:
    return Gates()


def _pending(gates: Gates, run_id: uuid.UUID, workspace_id: uuid.UUID = WS) -> uuid.UUID:
    """The one gate the run waits at, as the queue lists it."""
    rows = gates.client(workspace_id).get("/approvals", params={"status": "pending"}).json()
    ids = [uuid.UUID(r["id"]) for r in rows]
    [request] = [
        i
        for i in ids
        if asyncio.run(gates.approvals.get(i, workspace_id=workspace_id)).workflow_run_id == run_id
    ]
    return request


def _rows(context: dict[str, Any], section: str) -> list[str]:
    return [r["text"] for r in context["requirements"] if r["section"] == section]


def _manifest(**fields: Any) -> SpecManifest:
    return SpecManifest.model_validate({"id": "SPEC-9", "name": "Version", **fields})


def test_the_spec_gate_shows_what_the_run_was_asked_to_do(gates: Gates) -> None:
    run_id = gates.start(gates.task(**ASKED), *TO_SPEC)

    context = gates.context(_pending(gates, run_id))

    assert context["details_missing"] is None
    assert context["goal"] == "Show the version"
    assert _rows(context, "What was asked for") == [ASKED["description"]]
    [criterion] = [r for r in context["requirements"] if r["section"] == "Acceptance criteria"]
    assert criterion == {
        "section": "Acceptance criteria",
        "id": "AC-1",
        "text": "The footer shows the version",
    }
    assert _rows(context, "Repository") == ["acme/app, from branch release"]
    assert _rows(context, "Paths it may change") == ["src/footer/**"]
    assert _rows(context, "Actions it may take") == ["write_file"]
    assert _rows(context, "Actions it may not take") == ["deploy"]
    assert context["run_trace_ref"]["workflow_run_id"] == str(run_id)


def test_the_spec_gate_shows_the_objective_the_run_kept(gates: Gates) -> None:
    """The run's own objective outlives an edit to its task."""
    run_id = gates.start(gates.task(**ASKED), *TO_SPEC)
    kept = {
        "objective": "Show the build number",
        "description": "As first filed.",
        "acceptance_criteria": [{"id": "AC-7", "text": "The build number shows"}],
    }
    with gates.factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        run.context = {**run.context, "trigger": {"objective": kept}}
        s.commit()

    context = gates.context(_pending(gates, run_id))

    assert context["goal"] == "Show the build number"
    assert _rows(context, "What was asked for") == ["As first filed."]
    assert _rows(context, "Acceptance criteria") == ["The build number shows"]


def test_the_spec_gate_shows_the_tasks_spec_as_last_saved(gates: Gates) -> None:
    for text in ("The first wording", "The last wording"):
        with gates.factory() as s:
            record_version(
                s,
                workspace_id=WS,
                manifest=_manifest(
                    requirements=[{"id": "R1", "text": text}],
                    acceptance_criteria=[{"id": "AC-1", "text": "It shows", "req_refs": ["R1"]}],
                    non_goals=[{"id": "N1", "text": "The changelog"}],
                ),
                spec_md="",
                manifest_yaml="",
                created_by=None,
            )
    run_id = gates.start(gates.task(spec_id=spec_id_for_key("SPEC-9")), *TO_SPEC)

    context = gates.context(_pending(gates, run_id))

    assert context["details_missing"] is None
    assert _rows(context, "Requirements") == ["The last wording"]
    assert _rows(context, "Acceptance criteria") == ["It shows"]
    assert _rows(context, "Out of scope") == ["The changelog"]


def test_a_gate_warns_of_a_spec_criterion_that_no_task_carries(gates: Gates) -> None:
    """#828: a run proves its own task's criteria, so one without a task is said out loud."""
    both = [{"id": i, "text": f"{i} holds", "req_refs": ["R1"]} for i in ("AC-1", "AC-2")]
    with gates.factory() as s:
        record_version(
            s,
            workspace_id=WS,
            manifest=_manifest(
                requirements=[{"id": "R1", "text": "Show it"}], acceptance_criteria=both
            ),
            spec_md="",
            manifest_yaml="",
            created_by=None,
        )
    spec_id = spec_id_for_key("SPEC-9")
    run_id = gates.start(gates.task(spec_id=spec_id, acceptance_criteria=both[:1]), *TO_SPEC)
    gate = _pending(gates, run_id)

    [warning] = gates.context(gate)["risk_flags"]
    assert warning["message"] == "No task of SPEC-9 carries AC-2: no run will prove it."

    gates.task(spec_id=spec_id, acceptance_criteria=both[1:])
    assert gates.context(gate)["risk_flags"] == []


@pytest.mark.parametrize(
    ("named", "warnings"),
    [("s-1", ["(confidence 0.55)"]), ("s-2", [])],  # s-2: drafted later, without a doubt
)
def test_the_spec_gate_says_when_the_verifier_doubted_its_scenarios(
    gates: Gates, named: str, warnings: list[str]
) -> None:
    run_id = gates.start(gates.task(**ASKED))
    unsure = {"confidence": 0.55, "why": "confidence_gate"}
    drafted = {"scenario_ids": ["s-1"], "dropped": 0, "reason": None, "unsure": unsure}
    with gates.factory() as s:
        run = s.get_one(WorkflowRun, run_id)
        run.context = {**run.context, "held_out_drafting": {"d0": drafted}}
        s.commit()
    payload = {"held_out_scenarios": [{"id": named, "title": "Refunds"}]}
    gate = gates.request(GateType.SPEC, run_id=run_id, gate_payload=payload)

    context = gates.context(gate)

    assert context["gate_payload"]["held_out_scenarios"][0]["id"] == named
    flags = [f["message"] for f in context["risk_flags"] if f["source"] == "held_out_drafting"]
    assert len(flags) == len(warnings)
    assert all(text in flag for text, flag in zip(warnings, flags, strict=True))


def test_the_spec_gate_says_that_no_plan_follows_and_the_build_starts(gates: Gates) -> None:
    task_id = gates.task(**ASKED)
    gate = gates.request(
        GateType.SPEC, run_id=gates.start(task_id), gate_payload={"no_plan": "it has no spec"}
    )

    first = gates.context(gate)["requirements"][0]

    assert first["section"] == "What approving starts"
    assert "no separate plan" in first["text"]
    assert "Approving this spec starts the build." in first["text"]

    # A spec saved since then gives the run a plan, so its plan gate will open after all.
    with gates.factory() as s:
        s.get_one(Task, task_id).spec_id = uuid.uuid4()
        s.commit()
    assert _rows(gates.context(gate), "What approving starts") == []


def test_a_task_that_is_only_a_title_says_so(gates: Gates) -> None:
    run_id = gates.start(gates.task(), *TO_SPEC)

    context = gates.context(_pending(gates, run_id))

    assert "is its title" in context["details_missing"]


def _approve(gates: Gates, approval_id: uuid.UUID) -> None:
    decided = gates.client().post(
        f"/approvals/{approval_id}/decision", json={"decision": "approve"}
    )
    assert decided.status_code == 200, decided.text


def _to_plan_gate(gates: Gates, task_id: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """A run of the task waiting at its plan gate; returns ``(run_id, approval_id)``."""
    run_id = gates.start(task_id, *TO_SPEC)
    _approve(gates, _pending(gates, run_id))
    for event in TO_PLAN:
        resp = gates.client().post(f"/workflow/runs/{run_id}/transition", json={"event": event})
        assert resp.status_code == 200, resp.text
    return run_id, _pending(gates, run_id)


def _kept_plan(gates: Gates, run_id: uuid.UUID) -> dict[str, Any]:
    with gates.factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        return run.context[PLAN_KEY]


def _planned_task(gates: Gates) -> uuid.UUID:
    """The task made from the second requirement of a saved spec."""
    with gates.factory() as s:
        record_version(
            s,
            workspace_id=WS,
            manifest=_manifest(
                requirements=[
                    {"id": "R1", "text": "Read the version"},
                    {"id": "R2", "text": "Show it in the footer", "depends_on": ["R1"]},
                ],
                acceptance_criteria=[{"id": "AC-1", "text": "It shows", "req_refs": ["R2"]}],
                decisions=[
                    {"id": "ADR-1", "title": "Where", "status": "accepted", "decision": "At build"},
                    {"id": "ADR-2", "title": "Later", "decision": "TODO: state the decision"},
                ],
            ),
            spec_md="",
            manifest_yaml="",
            created_by=None,
        )
    return gates.task(key="SPEC-9-T2", spec_id=spec_id_for_key("SPEC-9"))


def _audited_plan(gates: Gates) -> Any:
    """What the audit row of the plan gate's approval says was approved."""
    [row] = [r for r in gates.audit.records if (r["gate"], r["status"]) == ("plan", "approved")]
    return row["metadata"]["plan"]


def test_a_run_of_a_task_with_no_spec_says_no_plan_was_written(gates: Gates) -> None:
    """#727: the plan gate still opens, and neither it nor the audit claims a plan."""
    run_id, approval_id = _to_plan_gate(gates, gates.task(**ASKED))

    context = gates.context(approval_id)

    assert context["gate_type"] == "plan"
    assert context["details_missing"].startswith("No plan was written for this run.")
    assert "this task has none" in context["details_missing"]
    assert _rows(context, "Plan") == []
    assert _rows(context, "Acceptance criteria") == ["The footer shows the version"]
    assert "this task has none" in _kept_plan(gates, run_id)["missing"]
    _approve(gates, approval_id)
    assert _audited_plan(gates) is None


def test_the_plan_gate_shows_the_plan_and_its_approval_names_it(gates: Gates) -> None:
    run_id, approval_id = _to_plan_gate(gates, _planned_task(gates))

    context = gates.context(approval_id)

    assert context["details_missing"] is None
    assert _rows(context, "Plan") == [
        "Read the version (another task)",
        "Show it in the footer (this run; after SPEC-9-T1; proven by AC-1)",
    ]
    assert _rows(context, "Design decisions") == ["Where (accepted): At build"]
    assert _rows(context, "Worked out from the spec") == ["SPEC-9, version 1"]
    plan = _kept_plan(gates, run_id)
    _approve(gates, approval_id)
    assert _audited_plan(gates) == {"sha256": plan["sha256"], "spec": "SPEC-9", "spec_version": 1}


def test_the_plan_gate_never_shows_a_plan_it_did_not_open_with(gates: Gates) -> None:
    run_id, approval_id = _to_plan_gate(gates, _planned_task(gates))
    with gates.factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        run.context = {**run.context, PLAN_KEY: {**run.context[PLAN_KEY], "sha256": "0" * 64}}
        s.commit()

    context = gates.context(approval_id)

    assert "not the one this gate opened with" in context["details_missing"]
    assert _rows(context, "Plan") == []


def _built(gates: Gates) -> uuid.UUID:
    """A run whose builder changed two files, as it stands at its pr gate."""
    run_id = gates.start(gates.task(**ASKED))
    change = {
        "repo": "acme/app",
        "changed_files": ["src/footer/a.ts", "src/footer/b.ts"],
        "diff_stat": {"insertions": 12, "deletions": 3},
    }
    with gates.factory() as s:
        for role, output in (("implementer", {"repo_change_sets": [change]}), ("reviewer", {})):
            s.add(
                AgentRun(
                    workspace_id=WS,
                    workflow_run_id=run_id,
                    role=role,
                    model="m",
                    output=output,
                )
            )
        s.add(
            RiskClassification(
                workspace_id=WS,
                workflow_run_id=run_id,
                commit_sha="a" * 40,
                derived_class=RiskClass.HIGH,
                final_class=RiskClass.HIGH,
                enforcement_mode="off",
            )
        )
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            PULL_REQUEST_KEY: {"number": 7, "url": "https://code.test/acme/app/pull/7"},
            CHECKS_KEY: [
                {"attempt": 1, "checks": [{"id": "tests", "outcome": "failed", "passed": False}]},
                {
                    "attempt": 2,
                    "checks": [{"id": "tests", "outcome": "passed", "passed": True}],
                    CRITERIA_KEY: [
                        {"id": "AC-1", "verdict": "proven"},
                        {"id": "AC-2", "verdict": "waiting_for_person"},
                    ],
                },
            ],
        }
        s.commit()
    return run_id


def test_the_pr_gate_shows_the_change_its_checks_and_its_risk(gates: Gates) -> None:
    run_id = _built(gates)

    context = gates.context(gates.request(GateType.PR, run_id=run_id))

    assert context["details_missing"] is None
    assert context["diff"] == {
        "files": [{"path": "src/footer/a.ts"}, {"path": "src/footer/b.ts"}],
        "files_changed": 2,
        "additions": 12,
        "deletions": 3,
        "summary": "Pull request #7: https://code.test/acme/app/pull/7",
    }
    assert context["verification"] == {"tests": {"status": "passed", "passed": True}}
    assert context["traceability"] == [
        {"requirement": "The footer shows the version", "ref": "AC-1", "covered": True},
        {"requirement": "AC-2", "ref": "AC-2", "status": "waiting_for_person"},
    ]
    assert [f["severity"] for f in context["risk_flags"]] == ["warning"]


def test_the_pr_gate_says_so_when_the_run_made_no_change(gates: Gates) -> None:
    run_id = gates.start(gates.task(**ASKED))

    context = gates.context(gates.request(GateType.PR, run_id=run_id))

    assert context["diff"] is None
    assert "none to review" in context["details_missing"]


@pytest.mark.parametrize("gate", [GateType.SPEC, GateType.PLAN, GateType.PR])
def test_a_gate_with_no_run_or_task_says_its_details_are_missing(
    gates: Gates, gate: GateType
) -> None:
    context = gates.context(gates.request(gate))

    assert "no run or task" in context["details_missing"]
    assert context["requirements"] == []


def test_a_gate_with_no_provider_says_its_details_are_missing(gates: Gates) -> None:
    context = gates.context(gates.request(GateType.INCIDENT_REMEDIATION))

    assert "only a title" in context["details_missing"]


@pytest.mark.parametrize("gate", [GateType.SPEC, GateType.PLAN, GateType.PR])
def test_a_gate_shows_nothing_of_another_workspaces_run_or_task(
    gates: Gates, gate: GateType
) -> None:
    run_id = _built(gates)
    task_id = gates.task(**ASKED)

    for request in (
        gates.request(gate, workspace_id=RIVAL, run_id=run_id),
        gates.request(gate, workspace_id=RIVAL, task_id=task_id),
    ):
        # Another workspace's own request, naming this one's run and task.
        context = gates.context(request, RIVAL)
        assert "no run or task" in context["details_missing"]
        assert (context["requirements"], context["diff"]) == ([], None)
        # And no one of this workspace reads theirs.
        assert gates.client(WS).get(f"/approvals/{request}/context").status_code == 404


def test_a_gate_shows_nothing_of_another_workspaces_spec(gates: Gates) -> None:
    """A spec's id comes from its key, so two workspaces' specs can share one."""
    with gates.factory() as s:
        record_version(
            s,
            workspace_id=RIVAL,
            manifest=_manifest(requirements=[{"id": "R1", "text": "The rival's secret plan"}]),
            spec_md="",
            manifest_yaml="",
            created_by=None,
        )
    run_id = gates.start(gates.task(spec_id=spec_id_for_key("SPEC-9"), **ASKED), *TO_SPEC)

    context = gates.context(_pending(gates, run_id))

    assert "rival" not in str(context)


def test_a_gate_warns_of_a_knowledge_source_that_cannot_sync(gates: Gates) -> None:
    run_id = gates.start(gates.task(**ASKED), *TO_SPEC)
    spec_gate = _pending(gates, run_id)
    assert gates.context(spec_gate)["risk_flags"] == []

    with gates.factory() as s:
        run = s.get_one(WorkflowRun, run_id)
        run.context = {**run.context, "knowledge_failed": ["handbook"]}
        s.commit()

    context = gates.context(spec_gate)
    [warning] = context["risk_flags"]
    assert warning["severity"] == "warning" and "handbook" in warning["message"]
    assert context["run_held"] is None


def test_the_spec_and_plan_gates_say_when_no_agent_could_run(gates: Gates) -> None:
    """#793: before the first approval, not after the second."""

    def hold(run_id: uuid.UUID, **recorded: Any) -> None:
        with gates.factory() as s:
            run = s.get(WorkflowRun, run_id)
            assert run is not None
            run.context = {**run.context, **recorded}
            s.commit()

    run_id = gates.start(gates.task(**ASKED), *TO_SPEC)
    spec_gate = _pending(gates, run_id)
    assert gates.context(spec_gate)["run_held"] is None

    hold(run_id, policy_not_loaded="no_checks_declared", preconditions_unmet=["policy_loaded"])
    held = gates.context(spec_gate)["run_held"]
    assert "declares no checks" in held and "policy.yaml" in held
    assert held.endswith("The run then continues by itself.")

    run_id, plan_gate = _to_plan_gate(gates, gates.task(**ASKED))
    hold(run_id, policy_not_loaded=None, preconditions_unmet=["skill_profile_set"])
    assert "skill profiles" in gates.context(plan_gate)["run_held"]
