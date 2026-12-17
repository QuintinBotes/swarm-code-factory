"""Autonomy earned and lost per repository from measured evidence (#624, ADR-0021)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers.observability import get_factory_metrics_reader
from scf_api.routers.repositories import get_readiness_check, get_risk_rules_fetch
from scf_api.services import autonomy, factory_pause
from scf_api.services.autonomy import Evidence
from scf_contracts import RiskClass, UserRole
from scf_contracts.risk import RiskRules
from scf_db.models import (
    AgentRun,
    AuditLog,
    ChangeOutcome,
    ChangeVerdict,
    FactoryPause,
    IntegrationQueueEntry,
    RepositoryAutonomy,
    RepositoryConnection,
    Workspace,
)
from scf_db.models.change_audit import ChangeAudit
from scf_obs.analytics.factory import SqlFactoryMetricsReader

WS = uuid.UUID("00000000-0000-0000-0000-0000000000a1")  # the agent_session workspace
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-000000000624")
ADMIN = uuid.UUID("00000000-0000-0000-0000-00000000a624")
NOW = datetime(2026, 12, 14, 12, tzinfo=UTC)
REPO = "acme/widgets-624"

#: Every input of both bars, met.
MET = Evidence(
    settled_governed_changes=60,
    audited_changes=40,
    gate_audits={"red_team": (80, 0), "criterion_proof": (80, 0)},
    revert_rate=0.0,
    revert_rate_provisional=False,
    failed_verdict_share=0.02,
    unmeasured_verdict_share=0.1,
    agreement=dict.fromkeys(("spec", "plan", "pr"), (80, 80)),
    estimate_miss_share=0.0,
    canary_restore_rehearsed=True,
    ready=True,
    open_security_work=False,
    days_at_exception_only=31,
    human_touch_rate=0.05,
    person_wait_share=0.05,
    exceptions_per_100_runs=1,
    pages_per_week=0,
    failed_repaired_share=0.9,
    benchmark_regression=False,
    within_autonomy_budget=True,
    fuse_tripped_recently=False,
)

RULES = RiskRules.model_validate(
    {
        "enforcement": "enforcing",
        "default": "low",
        "derive": [{"id": "payments", "paths": ["src/pay/**"], "class": "high"}],
        "classes": {"high": {"approvals": 1, "deploy": "gated"}, "low": {"deploy": "auto"}},
    }
)


@pytest.fixture(autouse=True)
def _no_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCF_AUTONOMY_DISABLED", raising=False)


def _failing(conditions: list[autonomy.Condition]) -> list[str]:
    return [c.name for c in conditions if not c.passed]


# --------------------------------------------------------------------------- #
# The bars: pure functions                                                     #
# --------------------------------------------------------------------------- #


def test_every_condition_met_passes_both_bars() -> None:
    assert _failing(autonomy.exception_only_bar(MET)) == []
    assert _failing(autonomy.dark_bar(MET)) == []


def test_a_missing_input_reads_not_met_never_met() -> None:
    for bar in (autonomy.exception_only_bar, autonomy.dark_bar):
        conditions = bar(Evidence())
        assert conditions and _failing(conditions) == [c.name for c in conditions]


@pytest.mark.parametrize(
    ("change", "fails"),
    [
        ({"settled_governed_changes": 49}, "settled_governed_changes"),
        ({"audited_changes": 29}, "audited_changes"),
        # One false accept in 80 audits puts the 95% upper bound above 5%.
        ({"gate_audits": {"red_team": (80, 1)}}, "false_accept_upper_bound:red_team"),
        # No false accept, but 30 audits cannot bound the rate under 5%.
        ({"gate_audits": {"red_team": (30, 0)}}, "false_accept_upper_bound:red_team"),
        ({"revert_rate": 0.06}, "revert_rate"),
        ({"revert_rate_provisional": True}, "revert_rate_provisional"),
        ({"failed_verdict_share": 0.06}, "failed_verdict_share"),
        ({"unmeasured_verdict_share": 0.21}, "unmeasured_verdict_share"),
        (
            {"agreement": {"spec": (80, 80), "plan": (80, 80)}},
            ["agreement_decisions:pr", "agreement_lower_bound:pr"],
        ),
        (
            {"agreement": {"spec": (49, 49), "plan": (80, 80), "pr": (80, 80)}},
            ["agreement_decisions:spec", "agreement_lower_bound:spec"],
        ),
        # All 60 agreed, but 60 decisions put the lower bound under 95%.
        (
            {"agreement": {"spec": (60, 60), "plan": (80, 80), "pr": (80, 80)}},
            "agreement_lower_bound:spec",
        ),
        ({"estimate_miss_share": 0.03}, "estimate_miss_share"),
        ({"canary_restore_rehearsed": None}, "canary_restore_rehearsed"),
        ({"ready": False}, "ready"),
        ({"open_security_work": True}, "open_security_work"),
        ({"open_security_work": None}, "open_security_work"),
    ],
)
def test_each_exception_only_condition_can_fail_alone(
    change: dict[str, Any], fails: str | list[str]
) -> None:
    expected = [fails] if isinstance(fails, str) else fails
    assert _failing(autonomy.exception_only_bar(replace(MET, **change))) == expected


@pytest.mark.parametrize(
    ("change", "fails"),
    [
        ({"days_at_exception_only": 29}, "days_at_exception_only"),
        ({"human_touch_rate": 0.2}, "human_touch_rate"),
        ({"person_wait_share": 0.11}, "person_wait_share"),
        ({"exceptions_per_100_runs": 6}, "exceptions_per_100_runs"),
        ({"pages_per_week": 2}, "pages_per_week"),
        ({"failed_repaired_share": 0.7}, "failed_repaired_share"),
        ({"benchmark_regression": True}, "benchmark_regression"),
        ({"within_autonomy_budget": False}, "within_autonomy_budget"),
        ({"fuse_tripped_recently": True}, "fuse_tripped_recently"),
        ({"ready": False}, "ready"),
    ],
)
def test_each_dark_condition_can_fail_alone(change: dict[str, Any], fails: str) -> None:
    assert _failing(autonomy.dark_bar(replace(MET, **change))) == [fails]


def test_the_next_level_is_one_step_up() -> None:
    assert autonomy.next_level("supervised") == "exception_only"
    assert autonomy.next_level("exception_only") == "dark"
    assert autonomy.next_level("dark") is None
    assert autonomy.next_conditions(MET, "dark") == []


# --------------------------------------------------------------------------- #
# What a level allows                                                          #
# --------------------------------------------------------------------------- #


def test_supervised_leaves_every_change_to_a_person() -> None:
    c = autonomy.controls("supervised", RULES)
    assert (c.gates_enforced, c.automatic_threshold, c.deploy_authorised) == (False, None, False)
    assert c.needs_person(RiskClass.MINIMAL)


def test_a_level_never_loosens_the_policy_file() -> None:
    shadow = RULES.model_copy(update={"enforcement": "shadow"})
    assert autonomy.controls("dark", shadow).needs_person(RiskClass.MINIMAL)
    assert autonomy.controls("dark", None).needs_person(RiskClass.MINIMAL)
    minimal = RULES.model_copy(update={"automatic_threshold": RiskClass.MINIMAL})
    assert autonomy.controls("dark", minimal).needs_person(RiskClass.LOW)


@pytest.mark.parametrize("level", ["exception_only", "dark"])
def test_high_and_critical_need_a_person_at_every_level(level: autonomy.Level) -> None:
    c = autonomy.controls(level, RULES)
    assert c.gates_enforced and c.automatic_threshold is RiskClass.LOW
    assert not c.needs_person(RiskClass.LOW)
    for risk_class in (RiskClass.HIGH, RiskClass.CRITICAL):
        assert c.needs_person(risk_class) and not c.deploys_alone(risk_class)


def test_only_dark_deploys_alone_and_never_a_class_the_policy_gates() -> None:
    assert not autonomy.controls("exception_only", RULES).deploys_alone(RiskClass.LOW)
    assert autonomy.controls("dark", RULES).deploys_alone(RiskClass.LOW)
    gated = RULES.model_copy(
        update={"classes": {**RULES.classes, RiskClass.LOW: RULES.classes[RiskClass.HIGH]}}
    )
    assert not autonomy.controls("dark", gated).deploys_alone(RiskClass.LOW)


def test_a_class_the_policy_has_a_person_approve_is_never_approved_by_policy() -> None:
    asked = RULES.model_copy(
        update={"classes": {**RULES.classes, RiskClass.LOW: RULES.classes[RiskClass.HIGH]}}
    )
    for level in ("exception_only", "dark"):
        assert autonomy.controls(level, asked).needs_person(RiskClass.LOW)  # type: ignore[arg-type]
    assert not autonomy.controls("dark", RULES).needs_person(RiskClass.LOW)


def test_the_always_ask_rules_name_what_keeps_a_person_in() -> None:
    asks = autonomy.always_ask(RULES)
    assert asks[0] == "high and critical changes always need a person"
    assert "high changes need 1 approval(s)" in asks
    assert "high deployments wait for a person" in asks
    assert "rule payments: src/pay/** is at least high" in asks
    assert "no readable risk_rules: every change needs a person" in autonomy.always_ask(None)


# --------------------------------------------------------------------------- #
# Evidence, proposals, confirmation and the fuse, on a database                #
# --------------------------------------------------------------------------- #


def _connect(
    session: Session, workspace_id: uuid.UUID = WS, name: str = REPO
) -> RepositoryConnection:
    if session.get(Workspace, workspace_id) is None:
        session.add(Workspace(id=workspace_id, name="Other", slug=f"ws-{workspace_id.hex[-6:]}"))
    conn = RepositoryConnection(
        workspace_id=workspace_id, repo_id="624", name=name, default_branch="main"
    )
    session.add(conn)
    session.commit()
    return conn


def _metrics(session: Session) -> SqlFactoryMetricsReader:
    return SqlFactoryMetricsReader(sessionmaker(bind=session.get_bind(), expire_on_commit=False))


def _change(
    session: Session, number: int, *, at: datetime, flow: uuid.UUID | None = None, **kw: Any
) -> ChangeOutcome:
    run = AgentRun(workspace_id=WS, workflow_run_id=flow or uuid.uuid4())
    session.add(run)
    session.flush()
    outcome = ChangeOutcome(
        workspace_id=WS,
        agent_run_id=run.id,
        repo_full_name=REPO,
        pr_number=number,
        outcome="landed",
        outcome_at=at,
        **kw,
    )
    session.add(outcome)
    session.flush()
    return outcome


def test_gather_reads_the_repositorys_changes_audits_and_verdicts(agent_session: Session) -> None:
    conn = _connect(agent_session)
    row = autonomy.autonomy_row(agent_session, conn)
    flow = uuid.uuid4()
    first = _change(agent_session, 1, at=NOW - timedelta(days=2), flow=flow)
    second = _change(agent_session, 2, at=NOW - timedelta(days=3))
    _change(agent_session, 3, at=NOW - timedelta(days=40))  # before the window
    for outcome, verdict in ((first, "failed"), (second, "unmeasured")):
        agent_session.add(
            ChangeVerdict(
                workspace_id=WS, change_outcome_id=outcome.id, verdict=verdict, decided_at=NOW
            )
        )
    agent_session.add(
        ChangeAudit(
            workspace_id=WS,
            workflow_run_id=flow,
            reason="sampled",
            criteria=["AC-1"],
            gates={"red_team": {"passed": True, "failed_before": False}},
            verdicts={"AC-1": "not_met"},
            would_accept=False,
        )
    )
    agent_session.commit()

    ev = autonomy.gather(agent_session, row, REPO, _metrics(agent_session), now=NOW, ready=True)

    assert (ev.settled_governed_changes, ev.audited_changes) == (2, 1)
    assert ev.gate_audits == {"red_team": (1, 1)}
    assert (ev.failed_verdict_share, ev.unmeasured_verdict_share) == (0.5, 0.5)
    assert ev.revert_rate is None and ev.revert_rate_provisional is None  # nothing landed then
    assert ev.agreement == {} and ev.estimate_miss_share is None
    assert ev.canary_restore_rehearsed is None and ev.ready is True
    assert ev.fuse_tripped_recently is False and ev.days_at_exception_only is None


def test_a_proposal_opens_only_when_every_condition_passes_and_only_once(
    agent_session: Session,
) -> None:
    row = autonomy.autonomy_row(agent_session, _connect(agent_session))
    failing = autonomy.exception_only_bar(replace(MET, ready=None))
    assert not autonomy.propose(agent_session, row, failing, now=NOW)
    assert row.proposed_level is None

    assert autonomy.propose(agent_session, row, autonomy.exception_only_bar(MET), now=NOW)
    assert (row.level, row.proposed_level) == ("supervised", "exception_only")
    assert not autonomy.propose(agent_session, row, autonomy.exception_only_bar(MET), now=NOW)
    assert agent_session.scalars(
        select(AuditLog.action).where(AuditLog.action == "autonomy.proposed")
    ).all() == ["autonomy.proposed"]


def _raise(session: Session, row: RepositoryAutonomy, to: str, conditions: Any = None) -> None:
    autonomy.change_level(
        session,
        row,
        to,  # type: ignore[arg-type]
        actor_id=ADMIN,
        reason="the evidence holds",
        conditions=conditions or (lambda: autonomy.exception_only_bar(MET)),
        now=NOW,
    )


def test_nothing_promotes_without_a_proposal_and_never_two_levels(agent_session: Session) -> None:
    row = autonomy.autonomy_row(agent_session, _connect(agent_session))
    with pytest.raises(autonomy.AutonomyRefused, match="no pending proposal"):
        _raise(agent_session, row, "exception_only")
    autonomy.propose(agent_session, row, autonomy.exception_only_bar(MET), now=NOW)
    with pytest.raises(autonomy.AutonomyRefused, match="no pending proposal"):
        _raise(agent_session, row, "dark")
    assert row.level == "supervised"


def test_a_stale_proposal_never_skips_a_level(agent_session: Session) -> None:
    row = autonomy.autonomy_row(agent_session, _connect(agent_session))
    row.proposed_level = "dark"  # left from before a drop to supervised
    agent_session.commit()
    with pytest.raises(autonomy.AutonomyRefused, match="no pending proposal"):
        _raise(agent_session, row, "dark")
    assert row.level == "supervised"


def test_no_raise_while_the_fuse_would_trip(agent_session: Session) -> None:
    row = autonomy.autonomy_row(agent_session, _connect(agent_session))
    autonomy.propose(agent_session, row, autonomy.exception_only_bar(MET), now=NOW)
    for number in (1, 2):
        _policy_integrated(agent_session, number)
        _change(
            agent_session, number, at=NOW - timedelta(days=3), reverted_at=NOW - timedelta(days=1)
        )
    agent_session.commit()
    with pytest.raises(autonomy.AutonomyRefused, match="the fuse would trip"):
        _raise(agent_session, row, "exception_only")
    assert row.level == "supervised"


def test_a_confirmed_proposal_raises_one_level_and_is_audited(agent_session: Session) -> None:
    row = autonomy.autonomy_row(agent_session, _connect(agent_session))
    autonomy.propose(agent_session, row, autonomy.exception_only_bar(MET), now=NOW)

    _raise(agent_session, row, "exception_only")

    assert (row.level, row.proposed_level) == ("exception_only", None)
    assert row.history == [
        {
            "from": "supervised",
            "to": "exception_only",
            "cause": "the evidence holds",
            "actor": f"user:{ADMIN}",
            "at": NOW.isoformat(),
        }
    ]
    entry = agent_session.scalars(
        select(AuditLog).where(AuditLog.action == "autonomy.level_changed")
    ).one()
    assert entry.actor_id == ADMIN and entry.details["to"] == "exception_only"


def test_a_proposal_whose_bar_no_longer_holds_is_not_confirmed(agent_session: Session) -> None:
    row = autonomy.autonomy_row(agent_session, _connect(agent_session))
    autonomy.propose(agent_session, row, autonomy.exception_only_bar(MET), now=NOW)
    # #609: readiness failed since the proposal: no promotion above supervised.
    with pytest.raises(autonomy.AutonomyRefused, match="ready"):
        _raise(
            agent_session,
            row,
            "exception_only",
            lambda: autonomy.exception_only_bar(replace(MET, ready=False)),
        )
    assert row.level == "supervised"


def test_no_raise_while_the_factory_is_paused(agent_session: Session) -> None:
    row = autonomy.autonomy_row(agent_session, _connect(agent_session))
    agent_session.add(
        FactoryPause(workspace_id=WS, reason="maintenance", paused_by="user:x", paused_at=NOW)
    )
    row.proposed_level, row.proposed_at = "exception_only", NOW
    agent_session.commit()
    with pytest.raises(autonomy.AutonomyRefused, match="paused"):
        _raise(agent_session, row, "exception_only")


def test_no_raise_while_a_benchmark_regression_holds_promotion(
    agent_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = autonomy.autonomy_row(agent_session, _connect(agent_session))
    row.proposed_level, row.proposed_at = "exception_only", NOW
    agent_session.commit()
    monkeypatch.setattr(autonomy, "promotion_hold", lambda _s, ws: "benchmark_regression: x")
    with pytest.raises(autonomy.AutonomyRefused, match="promotion is held"):
        _raise(agent_session, row, "exception_only")


def test_an_admin_may_lower_a_level_at_any_time(agent_session: Session) -> None:
    row = autonomy.autonomy_row(agent_session, _connect(agent_session))
    row.level, row.proposed_level = "dark", None
    _raise(agent_session, row, "supervised")
    assert row.level == "supervised" and row.history[-1]["actor"] == f"user:{ADMIN}"
    with pytest.raises(autonomy.AutonomyRefused, match="already"):
        _raise(agent_session, row, "supervised")


def _policy_integrated(session: Session, number: int) -> None:
    session.add(
        IntegrationQueueEntry(
            workspace_id=WS,
            repository=REPO,
            target_branch="main",
            pr_number=number,
            queued_head="a" * 40,
            head_sha="a" * 40,
            merge_method="squash",
            risk_class="low",
            classification_id=uuid.uuid4(),
            authorisation_id=uuid.uuid4(),
            state="integrated",
            reason="integrated",
        )
    )


def test_two_bad_policy_approved_changes_in_7_days_trip_the_fuse(agent_session: Session) -> None:
    row = autonomy.autonomy_row(agent_session, _connect(agent_session))
    row.level, row.proposed_level = "exception_only", "dark"
    for number in (1, 2, 3):
        _policy_integrated(agent_session, number)
    _change(agent_session, 1, at=NOW - timedelta(days=5), reverted_at=NOW - timedelta(days=1))
    # A change a person approved does not count, however it went.
    _change(agent_session, 9, at=NOW - timedelta(days=5), reverted_at=NOW - timedelta(days=1))
    assert autonomy.fuse_cause(agent_session, row, REPO, now=NOW) is None

    failed = _change(agent_session, 2, at=NOW - timedelta(days=4))
    agent_session.add(
        ChangeVerdict(
            workspace_id=WS,
            change_outcome_id=failed.id,
            verdict="failed",
            decided_at=NOW - timedelta(days=2),
        )
    )
    agent_session.flush()
    cause = autonomy.fuse_cause(agent_session, row, REPO, now=NOW)
    assert cause is not None and cause.startswith("2 policy-approved changes")
    # A week later, both are outside the window.
    assert autonomy.fuse_cause(agent_session, row, REPO, now=NOW + timedelta(days=7)) is None

    assert autonomy.trip_fuse(agent_session, row, cause, now=NOW)
    assert (row.level, row.proposed_level) == ("supervised", None)
    assert row.history[-1] == {
        "from": "exception_only",
        "to": "supervised",
        "cause": cause,
        "actor": "fuse",
        "at": NOW.isoformat(),
    }
    assert not autonomy.trip_fuse(agent_session, row, cause, now=NOW)  # nothing left to drop
    ev = autonomy.gather(agent_session, row, REPO, _metrics(agent_session), now=NOW, ready=True)
    assert ev.fuse_tripped_recently is True


def test_the_kill_switch_drops_the_repositories_it_covers(agent_session: Session) -> None:
    covered = autonomy.autonomy_row(agent_session, _connect(agent_session))
    elsewhere = autonomy.autonomy_row(agent_session, _connect(agent_session, OTHER_WS))
    covered.level = elsewhere.level = "dark"
    agent_session.commit()

    factory_pause.pause(
        agent_session,
        workspace_id=WS,
        actor=factory_pause.Actor("user:x", ADMIN),
        reason="something is wrong",
    )

    assert (covered.level, elsewhere.level) == ("supervised", "dark")
    assert covered.history[-1]["actor"] == "fuse"
    assert covered.history[-1]["cause"] == "the factory was paused: something is wrong"

    factory_pause.pause(
        agent_session, workspace_id=None, actor=factory_pause.Actor("cli:op"), reason="stop"
    )
    assert elsewhere.level == "supervised"

    from scf_db.models.paging import Page

    pages = {(p.workspace_id, p.reason) for p in agent_session.scalars(select(Page))}
    assert {(WS, "fuse_tripped"), (OTHER_WS, "fuse_tripped")} <= pages
    assert {(WS, "kill_switch"), (OTHER_WS, "kill_switch")} <= pages
    # Stopping what is stopped already pages no one again.
    factory_pause.pause(
        agent_session, workspace_id=None, actor=factory_pause.Actor("cli:op"), reason="again"
    )
    kills = agent_session.scalars(select(Page).where(Page.reason == "kill_switch")).all()
    assert len(kills) == 2


def test_open_security_work_trips_the_fuse(agent_session: Session) -> None:
    row = autonomy.autonomy_row(agent_session, _connect(agent_session))
    row.level = "exception_only"
    autonomy.record_security_work(agent_session, row, open_work=True, actor_id=ADMIN)
    assert row.level == "supervised" and row.open_security_work is True
    assert row.security_recorded_by == f"user:{ADMIN}"


def test_the_effective_level_is_supervised_while_autonomy_is_disabled(
    agent_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = autonomy.autonomy_row(agent_session, _connect(agent_session))
    row.level = "dark"
    agent_session.commit()
    assert autonomy.effective_level(agent_session, WS, REPO.upper()) == "dark"
    assert autonomy.effective_level(agent_session, WS, "acme/unknown") == "supervised"
    monkeypatch.setenv("SCF_AUTONOMY_DISABLED", "1")
    assert autonomy.effective_level(agent_session, WS, REPO) == "supervised"


def test_a_disconnected_repository_runs_supervised(agent_session: Session) -> None:
    conn = _connect(agent_session)
    autonomy.autonomy_row(agent_session, conn).level = "dark"
    conn.is_active = False
    agent_session.commit()
    assert autonomy.effective_level(agent_session, WS, REPO) == "supervised"


def test_the_inbox_shows_a_proposal_and_a_fresh_fuse_trip(agent_session: Session) -> None:
    row = autonomy.autonomy_row(agent_session, _connect(agent_session))
    now = datetime.now(UTC)
    autonomy.propose(agent_session, row, autonomy.exception_only_bar(MET), now=now)
    agent_session.commit()
    [item] = autonomy.inbox_items(agent_session, WS)
    assert (item.kind, item.title) == ("autonomy_proposal", f"Promote {REPO} to exception_only")

    autonomy.trip_fuse(agent_session, row, "two reverts", now=now)
    agent_session.commit()
    [item] = autonomy.inbox_items(agent_session, WS)
    assert (item.kind, item.reason, item.urgency) == ("autonomy_lowered", "two reverts", "blocking")
    assert autonomy.inbox_items(agent_session, OTHER_WS) == []


# --------------------------------------------------------------------------- #
# The routes                                                                   #
# --------------------------------------------------------------------------- #


class Worker:
    def __init__(self) -> None:
        self.gaps: list[dict[str, str]] = []
        self.rules: dict[str, Any] | None = RULES.model_dump(mode="json", by_alias=True)


@pytest.fixture
def worker() -> Worker:
    return Worker()


@pytest.fixture
def client_as(agent_session: Session, worker: Worker) -> Iterator[Any]:
    app = create_app()
    app.dependency_overrides[get_db] = lambda: agent_session
    app.dependency_overrides[get_readiness_check] = lambda: lambda *_: worker.gaps
    app.dependency_overrides[get_risk_rules_fetch] = lambda: lambda *_: worker.rules
    app.dependency_overrides[get_factory_metrics_reader] = lambda: _metrics(agent_session)

    def _as(role: UserRole) -> TestClient:
        app.dependency_overrides[get_current_principal] = lambda: Principal(
            user_id=ADMIN, workspace_id=WS, role=role, scopes=["*"]
        )
        return TestClient(app)

    yield _as


@pytest.fixture
def met(monkeypatch: pytest.MonkeyPatch) -> None:
    """The evidence meets every bar but readiness, which the worker answers."""

    def gather(*_: Any, ready: bool | None, **__: Any) -> Evidence:
        return replace(MET, ready=ready)

    monkeypatch.setattr(autonomy, "gather", gather)


def test_a_reader_sees_the_level_the_rules_the_conditions_and_the_history(
    client_as: Any, agent_session: Session
) -> None:
    conn = _connect(agent_session)
    body = client_as(UserRole.VIEWER).get(f"/repositories/{conn.id}/autonomy").json()

    assert body["repository"] == REPO
    assert (body["level"], body["effective_level"], body["next_level"]) == (
        "supervised",
        "supervised",
        "exception_only",
    )
    assert "rule payments: src/pay/** is at least high" in body["always_ask"]
    conditions = {c["name"]: c for c in body["conditions"]}
    assert conditions["ready"] == {
        "name": "ready",
        "value": True,
        "target": "true",
        "passed": True,
        "detail": None,
    }
    assert conditions["canary_restore_rehearsed"]["passed"] is False
    assert conditions["settled_governed_changes"]["value"] == 0
    assert body["history"] == [] and body["proposed_level"] is None


def test_another_workspaces_repository_is_not_found(client_as: Any, agent_session: Session) -> None:
    foreign = _connect(agent_session, OTHER_WS)
    client = client_as(UserRole.ADMIN)
    assert client.get(f"/repositories/{foreign.id}/autonomy").status_code == 404
    put = {"level": "supervised", "reason": "x"}
    assert client.put(f"/repositories/{foreign.id}/autonomy", json=put).status_code == 404


def test_only_an_admin_changes_a_level(client_as: Any, agent_session: Session) -> None:
    conn = _connect(agent_session)
    put = {"level": "exception_only", "reason": "x"}
    for role in (UserRole.VIEWER, UserRole.MEMBER):
        resp = client_as(role).put(f"/repositories/{conn.id}/autonomy", json=put)
        assert resp.status_code == 403
    resp = client_as(UserRole.MEMBER).put(
        f"/repositories/{conn.id}/autonomy/security-work", json={"open": False}
    )
    assert resp.status_code == 403


def test_a_raise_with_no_proposal_is_refused(client_as: Any, agent_session: Session) -> None:
    conn = _connect(agent_session)
    resp = client_as(UserRole.ADMIN).put(
        f"/repositories/{conn.id}/autonomy", json={"level": "exception_only", "reason": "x"}
    )
    assert resp.status_code == 409
    assert "no pending proposal" in resp.json()["detail"]


def test_an_admin_confirms_a_proposal_only_while_the_repository_is_ready(
    client_as: Any, agent_session: Session, worker: Worker, met: None
) -> None:
    conn = _connect(agent_session)
    row = autonomy.autonomy_row(agent_session, conn)
    row.proposed_level, row.proposed_at = "exception_only", NOW
    agent_session.commit()
    client = client_as(UserRole.ADMIN)
    put = {"level": "exception_only", "reason": "the bar is met"}

    worker.gaps = [{"code": "no_tests_command", "detail": "none"}]
    resp = client.put(f"/repositories/{conn.id}/autonomy", json=put)
    assert resp.status_code == 409 and "ready" in resp.json()["detail"]

    worker.gaps = []
    body = client.put(f"/repositories/{conn.id}/autonomy", json=put).json()
    assert (body["level"], body["proposed_level"], body["next_level"]) == (
        "exception_only",
        None,
        "dark",
    )
    assert body["history"][-1]["cause"] == "the bar is met"


def test_an_admin_lowers_a_level_and_records_security_work(
    client_as: Any, agent_session: Session
) -> None:
    conn = _connect(agent_session)
    row = autonomy.autonomy_row(agent_session, conn)
    row.level = "dark"
    agent_session.commit()
    client = client_as(UserRole.ADMIN)

    body = client.put(
        f"/repositories/{conn.id}/autonomy", json={"level": "exception_only", "reason": "care"}
    ).json()
    assert body["level"] == "exception_only"

    body = client.put(f"/repositories/{conn.id}/autonomy/security-work", json={"open": True}).json()
    assert (body["level"], body["open_security_work"]) == ("supervised", True)
    assert body["history"][-1]["actor"] == "fuse"


def test_fuse_counts_failed_policy_pr_gates_once_per_change(agent_session: Session) -> None:
    from scf_contracts.autonomy import AUTO_APPROVER, policy_decider
    from scf_db.models import ApprovalRequest, ApprovalStatus
    from scf_db.models.enums import ApprovalGate

    row = autonomy.autonomy_row(agent_session, _connect(agent_session))
    _policy_integrated(agent_session, 1)
    for number in (1, 2):
        flow = uuid.uuid4()
        _change(agent_session, number, flow=flow, at=NOW, reverted_at=NOW)
        agent_session.add(
            ApprovalRequest(
                workspace_id=WS,
                workflow_run_id=flow,
                gate=ApprovalGate.PR,
                status=ApprovalStatus.APPROVED,
                decided_at=NOW,
                payload={"policy_decider": policy_decider(AUTO_APPROVER, {})},
            )
        )
        agent_session.flush()
        cause = autonomy.fuse_cause(agent_session, row, REPO, now=NOW)
        assert (cause is not None) == (number == 2)


def test_intake_is_opt_in_admin_only_and_workspace_scoped(
    client_as: Any, agent_session: Session
) -> None:
    _connect(agent_session, OTHER_WS)
    foreign = agent_session.get(Workspace, OTHER_WS)
    assert foreign is not None
    foreign.settings = {"intake": {"sources": ["flaky_check"], "daily_cap": 5}}
    workspace = agent_session.get(Workspace, WS)
    assert workspace is not None
    workspace.settings = {"other": True}
    agent_session.commit()
    url = "/autonomy/intake"
    body = {"sources": ["tracker_ready", "dependency_update", "repair"], "daily_cap": 3}
    reader = client_as(UserRole.VIEWER)
    assert reader.get(url).json() == {"sources": [], "daily_cap": 1}
    assert client_as(UserRole.MEMBER).put(url, json=body).status_code == 403
    admin = client_as(UserRole.ADMIN)
    assert admin.put(url, json={**body, "daily_cap": -1}).status_code == 422
    assert admin.put(url, json={"sources": ["unknown"]}).status_code == 422
    assert admin.put(url, json=body).json() == body
    assert client_as(UserRole.VIEWER).get(url).json() == body
    assert workspace.settings["other"] is True
    assert foreign.settings["intake"]["daily_cap"] == 5
    assert (
        agent_session.scalar(
            select(AuditLog).where(AuditLog.action == "autonomy.intake_changed")
        ).after
        == body
    )
