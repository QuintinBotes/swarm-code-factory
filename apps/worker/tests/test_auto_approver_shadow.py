"""The auto-approver in shadow: what it would decide at each gate, and why (#615).

Hermetic: in-memory SQLite; the repository's rules and CI are stubbed.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

import scf_worker.auto_approver as auto_approver
import scf_worker.temporal_main as temporal_main
from scf_api.services.auto_approver import GATE_OPINION, GateOpinion, agreement
from scf_contracts import RiskClass, RiskEvaluation, RiskRules
from scf_contracts.attestation import DigestSet, Statement, Subject, encode_statement
from scf_db.base import Base
from scf_db.models import (
    ApprovalRequest,
    Attestation,
    Project,
    Task,
    User,
    WorkflowRun,
    Workspace,
)
from scf_db.models.audit import AuditLog
from scf_db.models.enums import ApprovalGate, ApprovalStatus
from scf_db.models.held_out import HeldOutScenario
from scf_db.risk_repository import RiskRepository
from scf_worker.auto_approver import judge_decided_gates, judge_gate, with_shadow_opinion
from scf_workflow.temporal.payloads import ApprovalInput

WS = uuid.UUID("00000000-0000-0000-0000-000000000615")
OTHER = uuid.UUID("00000000-0000-0000-0000-000000000616")
REPO = "acme/app"
HEAD = "h" * 40
RULES = RiskRules.model_validate(
    {
        "enforcement": "enforcing",
        "default": "low",
        "derive": [
            {"id": "auth", "paths": ["src/auth/**"], "class": "high"},
            {"id": "keys", "paths": ["src/keys/**"], "class": "critical"},
        ],
    }
)
CRITERION = {"id": "AC-1", "text": "The page lists ten rows"}
PLAN = {"steps": [{"key": "s1", "text": "List them", "criteria": ["AC-1"], "this_run": True}]}


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sf() as s:
        for ws in (WS, OTHER):
            s.add(Workspace(id=ws, name=str(ws), slug=str(ws)))
        s.commit()
    yield sf
    engine.dispose()


@pytest.fixture(autouse=True)
def host(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The repository's rules, and whether CI on the pull request's head is green."""
    state: dict[str, Any] = {"rules": RULES, "green": True, "read": []}

    def ci(repo: str, ref: str, **_: Any) -> tuple[bool, str, list[Any]]:
        state["read"].append((repo, ref))
        if state["green"] is None:
            raise RuntimeError("the host does not answer")
        return state["green"], "", []

    monkeypatch.setattr(auto_approver, "repository_rules", lambda *_: state["rules"])
    monkeypatch.setattr(auto_approver, "commit_ci", ci)
    return state


def _run(
    factory: sessionmaker[Session],
    *,
    allowed_paths: tuple[str, ...] = ("src/web/**",),
    criteria: tuple[Any, ...] = (CRITERION,),
    scenario: str | None = "draft",
    context: dict[str, Any] | None = None,
    repo: str | None = REPO,
    final: RiskClass | None = None,
) -> uuid.UUID:
    """A run of a task that passes every gate, unless the arguments say otherwise."""
    with factory() as s:
        project = Project(workspace_id=WS, name="Core", key=uuid.uuid4().hex[:8])
        s.add(project)
        s.flush()
        task = Task(
            workspace_id=WS,
            project_id=project.id,
            key=f"CORE-{uuid.uuid4().hex[:6]}",
            title="List ten rows",
            allowed_paths=list(allowed_paths),
            acceptance_criteria=list(criteria),
            repo_targets=[{"repo": repo, "base_branch": "main"}] if repo else [],
        )
        s.add(task)
        s.flush()
        run = WorkflowRun(
            workspace_id=WS, task_id=task.id, engine_backend="temporal", context=context or {}
        )
        s.add(run)
        s.flush()
        if scenario is not None:
            s.add(
                HeldOutScenario(
                    workspace_id=WS,
                    task_id=task.id,
                    workflow_run_id=run.id,
                    title="Ten rows",
                    files=[],
                    command="true",
                    drafted_by="agent:verifier",
                    state=scenario,
                )
            )
        if final is not None:
            RiskRepository(s).record_classification(
                WS,
                RiskEvaluation(derived_class=final, final_class=final),
                commit_sha=HEAD,
                signals={},
                enforcement_mode="enforcing",
                workflow_run_id=run.id,
            )
            statement = Statement(
                subject=[Subject(name=f"{REPO}@main", digest=DigestSet(gitCommit=HEAD))],
                predicateType="https://example.test/attestations/changeset/v1",
            )
            s.add(
                Attestation(
                    workspace_id=WS,
                    subject_digest="sha256:" + "0" * 64,
                    predicate_type=statement.predicateType,
                    envelope={"payload": encode_statement(statement)},
                    payload_hash="0" * 64,
                    keyid="k",
                    workflow_run_id=run.id,
                )
            )
        s.commit()
        return run.id


def _built(factory: sessionmaker[Session], final: RiskClass, **kwargs: Any) -> uuid.UUID:
    """A run whose change is reviewed, attested and classed ``final``."""
    context = {
        "pull_request": {"number": 7, "head": HEAD},
        "reviews": [{"attempt": 1, "verdict": "approve"}],
    }
    return _run(factory, final=final, context=context, **kwargs)


def _gate(
    factory: sessionmaker[Session],
    run_id: uuid.UUID,
    gate: str,
    status: ApprovalStatus = ApprovalStatus.PENDING,
    *,
    decided_at: datetime | None = None,
    by_person: bool = True,
) -> uuid.UUID:
    with factory() as s:
        decider = None
        if status is not ApprovalStatus.PENDING:
            decided_at = decided_at or datetime.now(UTC)
            if by_person:
                user = User(workspace_id=WS, email=f"{uuid.uuid4()}@example.test")
                s.add(user)
                s.flush()
                decider = user.id
        request = ApprovalRequest(
            workspace_id=WS,
            gate=ApprovalGate(gate),
            workflow_run_id=run_id,
            status=status,
            decided_by_id=decider,
            decided_at=decided_at,
        )
        s.add(request)
        s.commit()
        return request.id


def _opinions(factory: sessionmaker[Session], approval_id: uuid.UUID) -> list[GateOpinion]:
    with factory() as s:
        details = s.scalars(
            select(AuditLog.details)
            .where(AuditLog.action == GATE_OPINION, AuditLog.target_id == approval_id)
            .order_by(AuditLog.seq)
        ).all()
    return [GateOpinion.model_validate(d) for d in details]


def _judge(factory: sessionmaker[Session], run_id: uuid.UUID, gate: str) -> GateOpinion:
    approval_id = _gate(factory, run_id, gate)
    judge_gate(factory, WS, approval_id)
    [opinion] = _opinions(factory, approval_id)
    return opinion


# --------------------------------------------------------------------------- #
# The spec gate                                                                #
# --------------------------------------------------------------------------- #


def test_a_checkable_low_risk_spec_would_be_approved(factory: sessionmaker[Session]) -> None:
    run_id = _run(factory)

    opinion = _judge(factory, run_id, "spec")

    assert opinion.would_approve and opinion.reasons == []
    assert opinion.repository == REPO
    assert opinion.estimated_class is RiskClass.LOW
    assert opinion.decider.startswith("policy:auto-approver@sha256:")
    with factory() as s:
        [entry] = s.scalars(select(AuditLog).where(AuditLog.action == GATE_OPINION)).all()
        assert entry.actor_type == "system" and entry.workspace_id == WS
        assert entry.scope_id == run_id and entry.entry_hash is not None


@pytest.mark.parametrize(
    ("seed", "reasons"),
    [
        ({"criteria": ()}, ["no_acceptance_criteria"]),
        ({"criteria": ("The page loads",)}, []),
        (
            {"criteria": (CRITERION, {"id": "AC-2", "text": "It looks right", "kind": "person"})},
            ["criterion_needs_a_person: AC-2"],
        ),
        ({"scenario": None}, ["no_held_out_scenarios"]),
        ({"scenario": "rejected"}, ["no_held_out_scenarios"]),
        ({"scenario": "withdrawn"}, ["no_held_out_scenarios"]),
        ({"allowed_paths": ("src/auth/**",)}, ["risk_class_high"]),
        ({"allowed_paths": ("src/**",)}, ["risk_class_critical"]),
        # Nothing bounds the change, so the rules' fallback applies.
        ({"allowed_paths": ()}, ["risk_class_critical"]),
    ],
)
def test_why_a_spec_is_left_to_a_person(
    factory: sessionmaker[Session], seed: dict[str, Any], reasons: list[str]
) -> None:
    opinion = _judge(factory, _run(factory, **seed), "spec")

    assert opinion.reasons == reasons
    assert opinion.would_approve is (reasons == [])


def test_without_readable_risk_rules_nothing_would_be_approved(
    factory: sessionmaker[Session], host: dict[str, Any]
) -> None:
    host["rules"] = None

    opinion = _judge(factory, _run(factory), "spec")

    assert opinion.reasons == ["risk_class_unknown"]
    assert opinion.estimated_class is None


# --------------------------------------------------------------------------- #
# The plan gate                                                                #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("plan", "reasons"),
    [
        (PLAN, []),
        (None, ["no_plan"]),
        ({"missing": "the planner did not answer"}, ["no_plan"]),
        (
            {"steps": [{"key": "s1", "text": "x", "criteria": [], "this_run": True}]},
            ["criterion_not_planned: AC-1"],
        ),
        (
            {"steps": [{"key": "s2", "criteria": ["AC-1"], "this_run": False}]},
            ["no_plan"],
        ),
        ({**PLAN, "predicted_paths": ["src/web/list.py"]}, []),
        (
            {**PLAN, "predicted_paths": ["src/web/list.py", "src/auth/login.py"]},
            ["plan_outside_allowed_paths", "risk_class_high"],
        ),
    ],
)
def test_why_a_plan_is_left_to_a_person(
    factory: sessionmaker[Session], plan: dict[str, Any] | None, reasons: list[str]
) -> None:
    run_id = _run(factory, context={"plan": plan} if plan else {})

    assert _judge(factory, run_id, "plan").reasons == reasons


def test_the_paths_a_plan_predicts_narrow_the_estimate(factory: sessionmaker[Session]) -> None:
    plan = {**PLAN, "predicted_paths": ["src/web/list.py"]}
    run_id = _run(factory, allowed_paths=("src/**",), context={"plan": plan})

    spec, planned = _judge(factory, run_id, "spec"), _judge(factory, run_id, "plan")

    assert (spec.estimated_class, planned.estimated_class) == (RiskClass.CRITICAL, RiskClass.LOW)
    assert spec.estimate_rules == ["auth", "keys"]


# --------------------------------------------------------------------------- #
# The pr gate                                                                  #
# --------------------------------------------------------------------------- #


def test_an_eligible_low_risk_change_would_be_approved(
    factory: sessionmaker[Session], host: dict[str, Any]
) -> None:
    run_id = _built(factory, RiskClass.LOW)
    _judge(factory, run_id, "spec")

    opinion = _judge(factory, run_id, "pr")

    assert opinion.would_approve
    assert (opinion.estimated_class, opinion.final_class) == (RiskClass.LOW, RiskClass.LOW)
    assert opinion.estimate_missed is False
    assert host["read"] == [(REPO, HEAD)]


@pytest.mark.parametrize("green", [False, None])
def test_red_or_unreadable_checks_leave_a_change_to_a_person(
    factory: sessionmaker[Session], host: dict[str, Any], green: bool | None
) -> None:
    host["green"] = green

    opinion = _judge(factory, _built(factory, RiskClass.LOW), "pr")

    assert opinion.reasons == ["missing: required_checks_green"]


def test_rules_still_in_shadow_leave_a_change_to_a_person(
    factory: sessionmaker[Session], host: dict[str, Any]
) -> None:
    host["rules"] = RULES.model_copy(update={"enforcement": "shadow"})

    opinion = _judge(factory, _built(factory, RiskClass.LOW), "pr")

    assert opinion.reasons == ["missing: risk_rules_enforcing"]


def test_a_run_with_no_pull_request_is_left_to_a_person(factory: sessionmaker[Session]) -> None:
    assert _judge(factory, _run(factory), "pr").reasons == [
        "no_pull_request",
        "risk_class_unknown",
    ]


@pytest.mark.parametrize("gate", ["spec", "plan", "pr"])
@pytest.mark.parametrize(
    ("paths", "final"),
    [(("src/auth/**",), RiskClass.HIGH), (("src/keys/**",), RiskClass.CRITICAL)],
)
def test_high_and_critical_work_is_never_would_approve(
    factory: sessionmaker[Session], gate: str, paths: tuple[str, ...], final: RiskClass
) -> None:
    opinion = _judge(factory, _built(factory, final, allowed_paths=paths), gate)

    assert not opinion.would_approve
    assert f"risk_class_{final.value}" in opinion.reasons


def test_a_change_riskier_than_its_estimate_is_a_miss_and_held(
    factory: sessionmaker[Session],
) -> None:
    run_id = _built(factory, RiskClass.HIGH)
    _judge(factory, run_id, "spec")

    opinion = _judge(factory, run_id, "pr")

    assert opinion.estimate_missed is True
    assert "missing: risk_class_within_estimate" in opinion.reasons
    with factory() as s:
        [report] = agreement(s, WS)
    assert (report.repository, report.estimates, report.estimate_misses) == (REPO, 1, 1)


def test_the_plan_gates_estimate_is_the_one_compared(factory: sessionmaker[Session]) -> None:
    run_id = _built(factory, RiskClass.HIGH, allowed_paths=("src/**",))
    _judge(factory, run_id, "spec")  # critical: anything under src
    with factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        plan = {**PLAN, "predicted_paths": ["src/web/list.py"]}
        run.context = {**run.context, "plan": plan}
        s.commit()
    _judge(factory, run_id, "plan")

    opinion = _judge(factory, run_id, "pr")

    assert opinion.estimated_class is RiskClass.LOW and opinion.estimate_missed is True


# --------------------------------------------------------------------------- #
# When a gate is judged                                                        #
# --------------------------------------------------------------------------- #


def test_another_workspaces_gate_is_not_judged(factory: sessionmaker[Session]) -> None:
    approval_id = _gate(factory, _run(factory), "spec")

    judge_gate(factory, OTHER, approval_id)

    assert _opinions(factory, approval_id) == []


def test_a_run_with_no_repository_is_not_judged(factory: sessionmaker[Session]) -> None:
    approval_id = _gate(factory, _run(factory, repo=None), "spec")

    judge_gate(factory, WS, approval_id)

    assert _opinions(factory, approval_id) == []


def _input(run_id: uuid.UUID, gate: str = "spec") -> ApprovalInput:
    return ApprovalInput(
        workflow_run_id=run_id,
        workspace_id=WS,
        task_id=uuid.uuid4(),
        gate=gate,
        summary="s",
        idempotency_key="k",
    )


async def test_opening_a_gate_judges_it_and_changes_nothing_else(
    factory: sessionmaker[Session],
) -> None:
    run_id = _run(factory)
    approval_id = _gate(factory, run_id, "spec")

    async def create(_inp: ApprovalInput) -> uuid.UUID:
        return approval_id

    assert await with_shadow_opinion(factory, create)(_input(run_id)) == approval_id

    assert len(_opinions(factory, approval_id)) == 1
    with factory() as s:
        request = s.get(ApprovalRequest, approval_id)
        assert request is not None
        assert request.status is ApprovalStatus.PENDING
        assert "opinion" not in str(request.payload)


@pytest.mark.parametrize("fails", ["raises", "hangs"])
async def test_a_gate_that_cannot_be_judged_still_opens(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    def judge(*_: Any) -> None:
        if fails == "hangs":
            time.sleep(0.3)
        raise RuntimeError("no")

    monkeypatch.setattr(auto_approver, "judge_gate", judge)
    approval_id = uuid.uuid4()
    opened = with_shadow_opinion(factory, lambda _inp: approval_id, timeout=0.05)

    assert await opened(_input(uuid.uuid4())) == approval_id


async def test_a_gate_that_fails_to_open_still_fails(factory: sessionmaker[Session]) -> None:
    async def create(_inp: ApprovalInput) -> uuid.UUID:
        raise LookupError("no such run")

    with pytest.raises(LookupError):
        await with_shadow_opinion(factory, create)(_input(uuid.uuid4()))


async def test_the_worker_judges_the_gates_it_opens(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = _run(factory)
    approval_id = _gate(factory, run_id, "spec")
    monkeypatch.setattr(temporal_main, "approval_service", lambda _f: lambda _inp: approval_id)

    opened = temporal_main.build_activities(factory)._approval_fn
    assert opened is not None
    await opened(_input(run_id))  # type: ignore[misc]

    assert len(_opinions(factory, approval_id)) == 1


def test_a_pr_gate_is_judged_again_once_it_is_decided(
    factory: sessionmaker[Session], host: dict[str, Any]
) -> None:
    """Its checks have not run when it opens, so that opinion does not count."""
    run_id = _built(factory, RiskClass.LOW)
    host["green"] = False
    approval_id = _gate(factory, run_id, "pr")
    judge_gate(factory, WS, approval_id)
    with factory() as s:
        user = User(workspace_id=WS, email="sam@example.test")
        s.add(user)
        s.flush()
        request = s.get(ApprovalRequest, approval_id)
        assert request is not None
        request.status = ApprovalStatus.APPROVED
        request.decided_at, request.decided_by_id = datetime.now(UTC), user.id
        s.commit()
        assert agreement(s, WS)[0].gates == []
    host["green"] = True

    assert judge_decided_gates(factory) == 1
    assert judge_decided_gates(factory) == 0

    assert [o.would_approve for o in _opinions(factory, approval_id)] == [False, True]
    with factory() as s:
        [gate] = agreement(s, WS)[0].gates
    assert (gate.gate, gate.decisions, gate.agreed) == ("pr", 1, 1)


def test_the_sweep_judges_a_decided_gate_that_never_was(factory: sessionmaker[Session]) -> None:
    run_id = _run(factory)
    decided = _gate(factory, run_id, "spec", ApprovalStatus.REJECTED)
    pending = _gate(factory, run_id, "plan")
    old = _gate(
        factory,
        _run(factory),
        "spec",
        ApprovalStatus.APPROVED,
        decided_at=datetime.now(UTC) - timedelta(days=8),
    )
    by_policy = _gate(factory, _run(factory), "spec", ApprovalStatus.APPROVED, by_person=False)

    assert judge_decided_gates(factory) == 1

    assert len(_opinions(factory, decided)) == 1
    for untouched in (pending, old, by_policy):
        assert _opinions(factory, untouched) == []


def test_one_gate_that_cannot_be_judged_does_not_stop_the_sweep(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    gates = [_gate(factory, _run(factory), "spec", ApprovalStatus.APPROVED) for _ in range(2)]
    judged: list[uuid.UUID] = []

    def judge(_factory: Any, _ws: uuid.UUID, approval_id: uuid.UUID) -> None:
        judged.append(approval_id)
        raise RuntimeError("no")

    monkeypatch.setattr(auto_approver, "judge_gate", judge)
    judge_decided_gates(factory)

    assert set(judged) == set(gates)
