"""Automatic integration: resolving, checking and authorising a change (#195).

Hermetic: in-memory SQLite and a fake repository host; no network. The executor's
own refusals (the rule's ``enabled`` flag, the policy's merge gate) are covered in
``packages/board-core/tests``; these cover what the worker's dispatcher reads.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

import scf_api.services.automation_actions as automation_actions
from scf_api.services.auto_approver import GateOpinion, record_opinion
from scf_api.services.automation_actions import AUTO_INTEGRATION_SUBJECT, standing_authorisation
from scf_board.automation import ActionContext, EntitySnapshot, MergeCheck
from scf_contracts import Policy, RiskClass, RiskEvaluation, RiskRules
from scf_contracts.attestation import DigestSet, Statement, Subject, encode_statement
from scf_contracts.automation import (
    AutomationEntityType,
    AutomationTriggerEnvelope,
    AutomationTriggerSource,
    AutomationTriggerType,
)
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    ApprovalRequest,
    Attestation,
    ExternalRun,
    ExternalRunner,
    IntegrationQueueEntry,
    Project,
    Task,
    User,
    WorkflowRun,
    Workspace,
)
from scf_db.models.enums import ApprovalGate, ApprovalStatus, RunStatus
from scf_db.risk_repository import RiskRepository
from scf_worker.tasks import automations
from scf_worker.tasks.integration_queue import (
    AutoIntegrationDispatcher,
    NativeIntegrationQueue,
    QueuedChange,
    within_threshold,
)

WS = uuid.UUID("00000000-0000-0000-0000-000000000195")
REPO = "acme/app"
HEAD = "h" * 40
ENFORCING = Policy(
    repo_id=REPO, risk_rules=RiskRules(enforcement="enforcing", default=RiskClass.LOW)
)
GREEN = [{"name": "ci", "status": "completed", "conclusion": "success"}]


class FakeHost:
    """The repository host: pull requests by number, and check runs by commit."""

    def __init__(self, prs: dict[int, dict[str, Any]], runs: list[dict[str, Any]]) -> None:
        self.prs = prs
        self.runs = runs
        self.permissions: list[dict[str, str]] = []

    def __call__(self, workspace_id: uuid.UUID, repo: str, permissions: dict[str, str]) -> Any:
        self.permissions.append(permissions)
        return self

    def get_pull_request(self, repo: str, number: int) -> dict[str, Any]:
        return self.prs[number]

    def check_runs_for_ref(self, repo: str, ref: str) -> list[dict[str, Any]]:
        return self.runs

    def close(self) -> None:
        pass


class FakeQueue:
    """A second implementation of the queue interface."""

    def __init__(self) -> None:
        self.changes: list[QueuedChange] = []

    def enqueue(self, change: QueuedChange) -> str | None:
        self.changes.append(change)
        return None


def _pr(state: str = "open", head: str = HEAD) -> dict[str, Any]:
    return {"state": state, "merged": False, "head": {"sha": head}, "base": {"ref": "main"}}


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    engine.dispose()


def _seed(
    factory: sessionmaker[Session],
    *,
    prs: tuple[int, ...] = (7,),
    verdict: str = "approve",
    risk: RiskClass | None = RiskClass.LOW,
    fallback: bool = False,
    attested: bool = True,
) -> tuple[uuid.UUID, uuid.UUID | None]:
    """A task whose agent runs opened ``prs``; returns the task and its classification."""
    with factory() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.flush()
        project = Project(workspace_id=WS, name="Core", key="CORE")
        s.add(project)
        s.flush()
        task = Task(
            workspace_id=WS,
            project_id=project.id,
            key="CORE-195",
            title="Small change",
            repo_targets=[{"repo": REPO, "base_branch": "main"}],
        )
        s.add(task)
        s.flush()
        run_id = None
        if prs:  # the governed run opened the first; a direct agent run, any others
            run = WorkflowRun(
                workspace_id=WS,
                task_id=task.id,
                engine_backend="temporal",
                context={
                    "pull_request": {"number": prs[0], "head": HEAD},
                    "reviews": [{"attempt": 1, "verdict": verdict}],
                },
            )
            s.add(run)
            s.flush()
            run_id = run.id
        for number in prs[1:]:
            s.add(
                AgentRun(
                    workspace_id=WS,
                    task_id=task.id,
                    role="primary",
                    inputs={},
                    status=RunStatus.SUCCEEDED,
                    output={"artifacts": {"pull_request": {"number": number}}},
                )
            )
        classification_id = None
        if risk is not None:
            evaluation = RiskEvaluation(
                derived_class=risk, final_class=risk, fallback_applied=fallback
            )
            row = RiskRepository(s).record_classification(
                WS,
                evaluation,
                commit_sha=HEAD,
                signals={},
                enforcement_mode="enforcing",
                workflow_run_id=run_id,
            )
            classification_id = row.id
        if attested:
            statement = Statement(
                subject=[Subject(name=f"{REPO}@main", digest=DigestSet(gitCommit=HEAD))],
                predicateType="https://forge.dev/attestations/changeset/v1",
            )
            s.add(
                Attestation(
                    workspace_id=WS,
                    subject_digest="sha256:" + "0" * 64,
                    predicate_type=statement.predicateType,
                    envelope={"payload": encode_statement(statement)},
                    payload_hash="0" * 64,
                    keyid="k",
                    workflow_run_id=run_id,
                )
            )
        s.commit()
        return task.id, classification_id


def _ctx(task_id: uuid.UUID) -> ActionContext:
    envelope = AutomationTriggerEnvelope(
        trigger_type=AutomationTriggerType.TASK_STATUS_CHANGED,
        trigger_source=AutomationTriggerSource.BOARD_ACTIVITY,
        trigger_event_id=uuid.uuid4(),
        workspace_id=WS,
        project_id=uuid.uuid4(),
        entity_type=AutomationEntityType.TASK,
        entity_id=task_id,
    )
    snapshot = EntitySnapshot(entity_type=AutomationEntityType.TASK, entity_id=task_id)
    return ActionContext(
        rule_id=uuid.uuid4(), rule_name="ship small", snapshot=snapshot, envelope=envelope, depth=0
    )


def _check(
    factory: sessionmaker[Session],
    task_id: uuid.UUID,
    *,
    host: FakeHost | None = None,
    policy: Policy | None = ENFORCING,
    queue: FakeQueue | None = None,
) -> MergeCheck:
    dispatcher = AutoIntegrationDispatcher(
        factory,
        policy=policy,
        host=host or FakeHost({7: _pr()}, GREEN),
        queues=lambda repo: queue or FakeQueue(),
    )
    return dispatcher.check(ref=str(task_id), ctx=_ctx(task_id))


@pytest.mark.parametrize("governed", [True, False])
def test_a_change_an_external_runner_made_is_never_eligible(
    factory: sessionmaker[Session], governed: bool
) -> None:
    """#263: every other precondition holds for the governed change, and it is not enough."""
    task_id, _ = _seed(factory, risk=RiskClass.MINIMAL)
    assert _check(factory, task_id).missing == ()
    with factory() as s:
        owner = User(workspace_id=WS, email="o@a.test", role="member")
        s.add(owner)
        s.flush()
        runner = ExternalRunner(workspace_id=WS, owner_user_id=owner.id, name="laptop")
        run = AgentRun(
            workspace_id=WS,
            task_id=task_id,
            workflow_run_id=s.scalar(select(WorkflowRun.id)) if governed else None,
            inputs={},
            status=RunStatus.SUCCEEDED,
            output={"artifacts": {"head_commit": HEAD}},
        )
        s.add_all([runner, run])
        s.flush()
        s.add(
            ExternalRun(
                workspace_id=WS, agent_run_id=run.id, started_by=owner.id, runner_id=runner.id
            )
        )
        s.commit()
    assert _check(factory, task_id).missing == ("not_externally_executed",)


# --------------------------------------------------------------------------- #
# Criterion 3: exactly one open pull request from the task's agent runs        #
# --------------------------------------------------------------------------- #


def test_the_task_resolves_to_its_one_open_pull_request(factory: sessionmaker[Session]) -> None:
    task_id, classification_id = _seed(factory)

    check = _check(factory, task_id)

    assert check.missing == ()
    assert check.change["pull_request"] == 7
    assert check.change["head"] == HEAD
    assert check.change["classification_id"] == str(classification_id)


@pytest.mark.parametrize(
    ("prs", "open_states"), [((), {}), ((7, 8), {7: "open", 8: "open"})], ids=["none", "two"]
)
def test_no_or_several_open_pull_requests_is_an_error(
    factory: sessionmaker[Session], prs: tuple[int, ...], open_states: dict[int, str]
) -> None:
    task_id, _ = _seed(factory, prs=prs)
    host = FakeHost({n: _pr(state) for n, state in open_states.items()}, GREEN)

    with pytest.raises(LookupError, match=f"has {len(prs)} open pull requests"):
        _check(factory, task_id, host=host)


def test_a_closed_pull_request_does_not_count(factory: sessionmaker[Session]) -> None:
    task_id, _ = _seed(factory, prs=(7, 8))
    host = FakeHost({7: _pr("closed"), 8: _pr()}, GREEN)

    check = _check(factory, task_id, host=host)

    assert check.change["pull_request"] == 8
    # A direct agent run's pull request was neither independently reviewed nor attested.
    assert {"independent_review_passing", "attestation_for_head"} <= set(check.missing)


def test_another_workspaces_task_is_not_resolved(factory: sessionmaker[Session]) -> None:
    _seed(factory)

    with pytest.raises(LookupError, match="no task"):
        _check(factory, uuid.uuid4())


def test_the_check_reads_with_a_read_only_token(factory: sessionmaker[Session]) -> None:
    task_id, _ = _seed(factory)
    host = FakeHost({7: _pr()}, GREEN)

    _check(factory, task_id, host=host)

    assert host.permissions == [{"contents": "read", "pull_requests": "read", "checks": "read"}]


# --------------------------------------------------------------------------- #
# Criterion 4: each precondition, removed, makes the change ineligible        #
# --------------------------------------------------------------------------- #


SHADOW = Policy(repo_id=REPO, risk_rules=RiskRules(enforcement="shadow", default=RiskClass.LOW))
FAILED = [{"name": "ci", "status": "completed", "conclusion": "failure"}]


@pytest.mark.parametrize(
    ("seed", "policy", "runs", "missing"),
    [
        ({}, SHADOW, GREEN, "risk_rules_enforcing"),
        ({}, Policy(repo_id=REPO), GREEN, "risk_rules_enforcing"),
        ({"risk": None}, ENFORCING, GREEN, "classification_for_head"),
        ({"fallback": True}, ENFORCING, GREEN, "classification_without_fallback"),
        ({"risk": RiskClass.HIGH}, ENFORCING, GREEN, "risk_class_within_threshold"),
        ({}, ENFORCING, FAILED, "required_checks_green"),
        ({}, ENFORCING, [], "required_checks_green"),
        ({"verdict": "request_changes"}, ENFORCING, GREEN, "independent_review_passing"),
        ({"attested": False}, ENFORCING, GREEN, "attestation_for_head"),
    ],
    ids=[
        "shadow",
        "no-risk-rules",
        "unclassified",
        "fallback",
        "above-threshold",
        "checks-failed",
        "no-checks",
        "review-not-passing",
        "unattested",
    ],
)
def test_each_missing_precondition_is_named(
    factory: sessionmaker[Session],
    seed: dict[str, Any],
    policy: Policy,
    runs: list[dict[str, Any]],
    missing: str,
) -> None:
    task_id, _ = _seed(factory, **seed)

    check = _check(factory, task_id, host=FakeHost({7: _pr()}, runs), policy=policy)

    assert check.missing == (missing,)


@pytest.mark.parametrize(
    ("estimate", "missing"),
    [
        (RiskClass.MINIMAL, ("risk_class_within_estimate",)),
        (RiskClass.LOW, ()),
        (RiskClass.HIGH, ()),
    ],
)
def test_a_change_riskier_than_its_estimate_waits_for_a_person(
    factory: sessionmaker[Session], estimate: RiskClass, missing: tuple[str, ...]
) -> None:
    """#615 criterion 1: the estimate made at the run's spec or plan gate is a bound."""
    task_id, _ = _seed(factory)
    with factory() as s:
        run = s.scalars(select(WorkflowRun)).one()
        gate = ApprovalRequest(workspace_id=WS, gate=ApprovalGate.SPEC, workflow_run_id=run.id)
        s.add(gate)
        s.flush()
        opinion = GateOpinion(
            gate="spec", repository=REPO, decider="p", reasons=[], estimated_class=estimate
        )
        record_opinion(s, gate, opinion)
        s.commit()

    assert _check(factory, task_id).missing == missing


def test_a_classification_of_another_commit_does_not_count(
    factory: sessionmaker[Session],
) -> None:
    task_id, _ = _seed(factory)
    moved = FakeHost({7: _pr(head="n" * 40)}, GREEN)

    missing = _check(factory, task_id, host=moved).missing

    assert "classification_for_head" in missing
    assert "attestation_for_head" in missing


# --------------------------------------------------------------------------- #
# Criterion 5: the threshold                                                   #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("threshold", "eligible"),
    [
        (RiskClass.LOW, {RiskClass.MINIMAL, RiskClass.LOW}),
        (RiskClass.MINIMAL, {RiskClass.MINIMAL}),
    ],
)
def test_only_classes_at_or_below_the_threshold_are_eligible(
    threshold: RiskClass, eligible: set[RiskClass]
) -> None:
    rules = RiskRules(default=RiskClass.LOW, automatic_threshold=threshold)

    assert {c for c in RiskClass if within_threshold(c, rules)} == eligible


def test_high_and_critical_are_never_within_any_threshold() -> None:
    # A threshold above low cannot be loaded; even one built past validation does not admit them.
    rules = RiskRules.model_construct(default=RiskClass.LOW, automatic_threshold=RiskClass.CRITICAL)

    assert not within_threshold(RiskClass.HIGH, rules)
    assert not within_threshold(RiskClass.CRITICAL, rules)


# --------------------------------------------------------------------------- #
# Criterion 6: the dispatcher runs against another queue implementation       #
# --------------------------------------------------------------------------- #


def _native_queue(factory: sessionmaker[Session]) -> tuple[Any, Callable[[], list[Any]]]:
    """The host's native queue (#259); its changes are the entries it recorded."""

    def changes() -> list[Any]:
        with factory() as s:
            rows = s.scalars(select(IntegrationQueueEntry)).all()
        assert {r.queue for r in rows} == {"native"}
        return [
            QueuedChange(
                workspace_id=r.workspace_id,
                repository=r.repository,
                target_branch=r.target_branch,
                pr_number=r.pr_number,
                head_sha=r.queued_head,
                method=r.merge_method,
                risk_class=r.risk_class,
                classification_id=r.classification_id,
                authorisation_id=r.authorisation_id,
                workflow_run_id=r.workflow_run_id,
            )
            for r in rows
        ]

    return NativeIntegrationQueue(factory, kick=lambda *a, **k: None), changes


def _fake_queue(factory: sessionmaker[Session]) -> tuple[Any, Callable[[], list[Any]]]:
    queue = FakeQueue()
    return queue, lambda: queue.changes


@pytest.mark.parametrize("make_queue", [_fake_queue, _native_queue], ids=["fake", "native"])
def test_an_eligible_change_goes_to_the_queue_the_repository_uses(
    factory: sessionmaker[Session], make_queue: Any
) -> None:
    task_id, classification_id = _seed(factory)
    queue, changes = make_queue(factory)
    dispatcher = AutoIntegrationDispatcher(
        factory, policy=ENFORCING, host=FakeHost({7: _pr()}, GREEN), queues=lambda repo: queue
    )
    ctx = _ctx(task_id)

    commit = dispatcher.merge(
        check=dispatcher.check(ref=str(task_id), ctx=ctx), method="squash", ctx=ctx
    )

    assert commit is None  # queued
    [change] = changes()
    assert (change.repository, change.target_branch, change.pr_number) == (REPO, "main", 7)
    assert (change.head_sha, change.method) == (HEAD, "squash")
    assert change.classification_id == classification_id


# --------------------------------------------------------------------------- #
# Criterion 9: the standing authorisation                                      #
# --------------------------------------------------------------------------- #


def _opt_in(
    factory: sessionmaker[Session],
    status: ApprovalStatus,
    *,
    repo: str = REPO,
    decided: bool = True,
    at: datetime | None = None,
) -> uuid.UUID:
    with factory() as s:
        person = s.query(User).first()
        if person is None:
            person = User(workspace_id=WS, email="owner@acme.test", name="Owner")
            s.add(person)
            s.flush()
        row = ApprovalRequest(
            workspace_id=WS,
            subject_type=AUTO_INTEGRATION_SUBJECT,
            gate=ApprovalGate.AUTOMATION_ACTION,
            status=status,
            payload={"repository": repo},
            decided_by_id=person.id if decided else None,
            decided_at=at or datetime.now(UTC),
        )
        s.add(row)
        s.commit()
        return row.id


def test_an_approved_opt_in_is_the_standing_authorisation(
    factory: sessionmaker[Session],
) -> None:
    task_id, _ = _seed(factory)
    granted = _opt_in(factory, ApprovalStatus.APPROVED)

    assert _check(factory, task_id).authorisation_id == granted


def test_without_an_opt_in_nothing_stands(factory: sessionmaker[Session]) -> None:
    task_id, _ = _seed(factory)
    _opt_in(factory, ApprovalStatus.APPROVED, repo="acme/other")
    _opt_in(factory, ApprovalStatus.APPROVED, decided=False)  # no person decided it

    assert _check(factory, task_id).authorisation_id is None


def test_a_later_rejected_request_revokes_it(factory: sessionmaker[Session]) -> None:
    _seed(factory)
    earlier = datetime.now(UTC) - timedelta(days=1)
    _opt_in(factory, ApprovalStatus.APPROVED, at=earlier)
    with factory() as s:
        assert standing_authorisation(s, WS, REPO) is not None

    _opt_in(factory, ApprovalStatus.REJECTED)

    with factory() as s:
        assert standing_authorisation(s, WS, REPO) is None


# --------------------------------------------------------------------------- #
# Criterion 1: the mock is gone and the worker builds the real dispatcher     #
# --------------------------------------------------------------------------- #


def test_the_worker_executor_integrates_through_the_host(factory: sessionmaker[Session]) -> None:
    task_id, _ = _seed(factory)
    assert not hasattr(automation_actions, "MockGitHubMergeDispatcher")

    with factory() as session:
        executor = automations._build_executor(
            session, factory, _ctx(task_id).envelope, project_id=uuid.uuid4()
        )

    assert isinstance(executor._merges, AutoIntegrationDispatcher)
