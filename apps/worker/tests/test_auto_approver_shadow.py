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


# Stage 2 exercises the same activity, opinions and agreement query as shadow mode.


def _promote(factory: sessionmaker[Session], level: str = "exception_only") -> uuid.UUID:
    from scf_api.services.autonomy import autonomy_row
    from scf_db.models import RepositoryConnection

    with factory() as s:
        connection = RepositoryConnection(workspace_id=WS, name=REPO, repo_id="1")
        s.add(connection)
        s.flush()
        autonomy_row(s, connection).level = level
        s.commit()
        return connection.id


def _sample(
    factory: sessionmaker[Session],
    gate: str,
    *,
    decisions: int = 73,
    disagreements: int = 0,
    repository: str = REPO,
    workspace: uuid.UUID = WS,
) -> None:
    from scf_api.services.auto_approver import record_opinion

    with factory() as s:
        person = User(workspace_id=workspace, email=f"{uuid.uuid4()}@example.test")
        s.add(person)
        s.flush()
        for i in range(decisions):
            row = ApprovalRequest(
                id=uuid.uuid4(),
                workspace_id=workspace,
                gate=ApprovalGate(gate),
                status=ApprovalStatus.REJECTED if i < disagreements else ApprovalStatus.APPROVED,
                decided_by_id=person.id,
                decided_at=datetime.now(UTC),
            )
            s.add(row)
            record_opinion(
                s,
                row,
                GateOpinion(
                    gate=gate,
                    repository=repository,
                    reasons=[],
                    decider=auto_approver._decider(RULES),
                ),
            )
        s.commit()


def _open_gate(factory: sessionmaker[Session], run_id: uuid.UUID, gate: str = "spec") -> Any:
    from scf_worker.approval_activity import make_create_approval_fn

    with factory() as s:
        task_id = s.get_one(WorkflowRun, run_id).task_id
    inp = ApprovalInput(
        workflow_run_id=run_id,
        workspace_id=WS,
        task_id=task_id,
        gate=gate,
        idempotency_key=f"{run_id}:approval:{gate}:1",
    )
    return with_shadow_opinion(factory, make_create_approval_fn(factory))(inp)


@pytest.mark.parametrize(
    ("gate", "level"), [("spec", "exception_only"), ("plan", "dark"), ("pr", "exception_only")]
)
async def test_policy_decides_once_without_publishing_a_persons_request(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    gate: str,
    level: str,
) -> None:
    from scf_api.realtime import approval_events
    from scf_api.services import run_plan
    from scf_contracts import RealtimeEventType
    from scf_contracts.autonomy import PolicyApproval
    from scf_worker import approval_activity

    _promote(factory, level)
    _sample(factory, gate)
    run_id = _built(factory, RiskClass.LOW)
    monkeypatch.setattr(run_plan, "generate_plan", lambda *_: {**PLAN, "sha256": "abc"})
    monkeypatch.setattr(approval_activity, "review_rules_stamp", lambda *a, **kw: {})
    events = []
    monkeypatch.setattr(approval_events, "publish_sync", lambda url, event: events.append(event))

    result = await _open_gate(factory, run_id, gate)
    assert isinstance(result, PolicyApproval)
    assert result.risk_class is RiskClass.LOW
    assert await _open_gate(factory, run_id, gate) == result
    assert [event.type for event in events] == [RealtimeEventType.APPROVAL_DECIDED]
    [opinion] = _opinions(factory, result.approval_id)
    assert opinion.would_approve and opinion.decider == result.decider
    assert result.decider.startswith("policy:auto-approver@sha256:")
    with factory() as s:
        [request] = s.scalars(
            select(ApprovalRequest).where(ApprovalRequest.workflow_run_id == run_id)
        )
        assert request.id == result.approval_id and request.status is ApprovalStatus.APPROVED
        assert request.decided_at is not None and request.decided_by_id is None
        assert request.decision_reason == request.payload["policy_decider"] == result.decider
        if gate == "plan":
            assert request.payload["plan"]["sha256"] == "abc"
        [decision] = s.scalars(
            select(AuditLog).where(
                AuditLog.action == "approval.decided", AuditLog.target_id == request.id
            )
        )
        assert decision.actor_label == result.decider and decision.scope_id == run_id
        assert decision.details["lower_bound"] >= 0.95 and decision.entry_hash
        [sample] = agreement(s, WS)[0].gates
        assert (sample.gate, sample.decisions, sample.agreed) == (gate, 73, 73)


@pytest.mark.parametrize(
    "reason",
    [
        "supervised",
        "shadow",
        "needs_person",
        "above_threshold",
        "high",
        "critical",
        "no_scenario",
        "few",
        "bound",
        "disagreement",
        "repository",
        "gate",
        "workspace",
    ],
)
async def test_an_unearned_or_ineligible_gate_stays_in_shadow(
    factory: sessionmaker[Session],
    host: dict[str, Any],
    reason: str,
) -> None:
    _promote(factory, "supervised" if reason == "supervised" else "dark")
    _sample(
        factory,
        "plan" if reason == "gate" else "spec",
        repository="acme/another" if reason == "repository" else REPO,
        workspace=OTHER if reason == "workspace" else WS,
        decisions={"few": 49, "bound": 50}.get(reason, 73),
        disagreements=int(reason == "disagreement"),
    )
    overrides = {
        "shadow": {"enforcement": "shadow"},
        "above_threshold": {"automatic_threshold": "minimal"},
        "needs_person": {"classes": {"low": {"approvals": 1}}},
    }
    host["rules"] = RiskRules.model_validate({**RULES.model_dump(), **overrides.get(reason, {})})
    paths = {"high": "src/auth/**", "critical": "src/keys/**"}
    run_id = _run(
        factory,
        allowed_paths=(paths.get(reason, "src/web/**"),),
        scenario=None if reason == "no_scenario" else "draft",
    )
    approval_id = await _open_gate(factory, run_id)
    with factory() as s:
        row = s.get_one(ApprovalRequest, approval_id)
        assert row.status is ApprovalStatus.PENDING and "policy_decider" not in row.payload
    [opinion] = _opinions(factory, approval_id)
    assert opinion.would_approve == (reason not in ("high", "critical", "no_scenario"))


@pytest.mark.parametrize("stop", ["fuse", "repository", "workspace", "kill", "override"])
async def test_a_drop_while_judging_leaves_the_next_gate_to_a_person(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
) -> None:
    from scf_api.services.autonomy import trip_fuse
    from scf_api.services.factory_pause import Actor, pause
    from scf_contracts.autonomy import PolicyApproval
    from scf_db.models import RepositoryAutonomy

    connection = _promote(factory)
    _sample(factory, "spec")
    first = _run(factory)
    approved = await _open_gate(factory, first)
    assert isinstance(approved, PolicyApproval)

    def demote(*_: Any) -> RiskRules:
        with factory() as s:
            if stop == "override":
                monkeypatch.setenv("SCF_AUTONOMY_DISABLED", "1")
            elif stop == "fuse":
                row = s.scalars(select(RepositoryAutonomy)).one()
                trip_fuse(s, row, "security work", now=datetime.now(UTC))
                s.commit()
            else:
                pause(
                    s,
                    workspace_id=None if stop == "kill" else WS,
                    repository_id=connection if stop == "repository" else None,
                    actor=Actor("cli:admin"),
                    reason="maintenance",
                )
        return RULES

    monkeypatch.setattr(auto_approver, "repository_rules", demote)
    pending = await _open_gate(factory, _run(factory))
    assert _opinions(factory, pending)[0].would_approve
    assert await _open_gate(factory, first) == approved
    with factory() as s:
        assert s.get_one(ApprovalRequest, pending).status is ApprovalStatus.PENDING
        assert s.get_one(ApprovalRequest, approved.approval_id).status is ApprovalStatus.APPROVED


async def test_the_merge_attestation_names_policy_only_for_the_approved_head(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scf_contracts.attestation import decode_statement
    from scf_db.models import AgentRun
    from scf_worker import approval_activity, temporal_services
    from scf_workflow.temporal.payloads import GuardInputsRequest

    _promote(factory)
    _sample(factory, "pr")
    run_id = _built(factory, RiskClass.LOW)
    with factory() as s:
        s.add(
            AgentRun(
                workspace_id=WS,
                workflow_run_id=run_id,
                role="implementer",
                sandbox_kind="gvisor",
                output={"artifacts": {"head_commit": HEAD}},
            )
        )
        s.commit()
    monkeypatch.setattr(approval_activity, "review_rules_stamp", lambda *a, **kw: {})
    monkeypatch.setattr(temporal_services, "commit_ci", auto_approver.commit_ci)
    result = await _open_gate(factory, run_id, "pr")
    guard = GuardInputsRequest(workflow_run_id=run_id, workspace_id=WS, phase="merge")
    assert temporal_services._merge_guard(factory, guard).ci_status_green
    with factory() as s:
        signed = s.scalars(select(Attestation).where(Attestation.workflow_run_id == run_id)).all()
        [predicate] = [
            decode_statement(row.envelope["payload"]).predicate
            for row in signed
            if row.keyid != "k"
        ]
        assert predicate["policy_approver"] == result.decider
        assert predicate["human_approver"] is None
        run = s.get_one(WorkflowRun, run_id)
        run.context = {**run.context, "pull_request": {"number": 7, "head": "b" * 40}}
        s.commit()
    assert not temporal_services._merge_guard(factory, guard).ci_status_green


async def test_a_spec_gate_the_policy_answers_records_the_facts_behind_it(
    factory: sessionmaker[Session],
) -> None:
    """#775: a policy's approval rests on facts too, and nobody had them on a screen."""
    from scf_api.services.world_service import make_world_service
    from scf_db.models import SpecVersion, WorldDecision, WorldDecisionDue
    from scf_world import SourceKind, StatementInput

    _promote(factory)
    _sample(factory, "spec")
    run_id = _built(factory, RiskClass.LOW)
    spec_id = uuid.uuid4()
    with factory() as s:
        s.get_one(Task, s.get_one(WorkflowRun, run_id).task_id).spec_id = spec_id
        s.add(
            SpecVersion(
                workspace_id=WS,
                spec_id=spec_id,
                version_number=1,
                spec_key="SPEC-1",
                name="Search",
                status="draft",
                manifest_yaml="",
                spec_md="Search in Atlas",
                manifest={"id": "SPEC-1"},
            )
        )
        fact = make_world_service(s).assert_input(
            WS,
            StatementInput(phrase="runs on", subject_name="Atlas", value="Postgres 16"),
            source_kind=SourceKind.PERSON,
            actor="u1",
        )
        s.commit()

    result = await _open_gate(factory, run_id)
    assert await _open_gate(factory, run_id) == result

    with factory() as s:
        [decision] = s.scalars(select(WorldDecision))
        assert decision.fact_ids == [str(fact.fact.id)]
        assert decision.actor == result.decider
        assert (decision.links["shown"], decision.links["version"]) == (False, 1)
        assert list(s.scalars(select(WorldDecisionDue))) == []


async def test_a_spec_gate_left_to_a_person_records_nothing_yet(
    factory: sessionmaker[Session],
) -> None:
    from scf_db.models import WorldDecision, WorldDecisionDue

    _promote(factory, "supervised")
    run_id = _built(factory, RiskClass.LOW)
    with factory() as s:
        s.get_one(Task, s.get_one(WorkflowRun, run_id).task_id).spec_id = uuid.uuid4()
        s.commit()
    await _open_gate(factory, run_id)
    with factory() as s:
        assert list(s.scalars(select(WorldDecision))) == []
        assert list(s.scalars(select(WorldDecisionDue))) == []
