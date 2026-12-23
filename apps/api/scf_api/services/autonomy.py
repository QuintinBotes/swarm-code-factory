"""Earn and lose autonomy per repository from measured evidence (#624, ADR-0021).

A repository is ``supervised``, ``exception_only`` or ``dark``. The factory measures the
bar for the next level (:func:`gather`, :func:`next_conditions`) and, when every
condition passes, opens a proposal (:func:`propose`). Only an admin raises a level, one
step at a time and only on a pending proposal (:func:`change_level`). The fuse
(:func:`trip_fuse`) drops a repository to ``supervised`` on its own. A missing input
reads "not met", never met.

What the level allows is :func:`controls`: #615's enforcing auto-approver, the
automatic threshold and #623's deploy authorisation ask it, through
:func:`effective_level`. It never loosens the policy file, and ``high`` and ``critical``
changes need a person at every level.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from scf_api.schemas.inbox import InboxItem
from scf_api.services.audit import SqlAuditWriter
from scf_api.services.auto_approver import agreement, agreement_lower_bound
from scf_api.services.change_audit import gate_report
from scf_contracts import RiskClass
from scf_contracts.audit import AuditEvent, AuditSeverity
from scf_contracts.exception_reasons import ExceptionReason
from scf_contracts.risk import RiskRules
from scf_db.benchmark_checks import promotion_hold
from scf_db.factory_pause import autonomy_stopped
from scf_db.models import (
    AgentRun,
    ApprovalRequest,
    ApprovalStatus,
    ChangeOutcome,
    ChangeVerdict,
    IntegrationQueueEntry,
    RepositoryAutonomy,
    RepositoryConnection,
)
from scf_db.models.change_audit import ChangeAudit
from scf_db.models.enums import ApprovalGate
from scf_db.paging import raise_page
from scf_obs.analytics.factory import SqlFactoryMetricsReader
from scf_world.governance import MIN_BOUND, MIN_DECISIONS

__all__ = [
    "DARK",
    "EXCEPTION_ONLY",
    "FUSE",
    "LEVELS",
    "SUPERVISED",
    "AutonomyControls",
    "AutonomyRefused",
    "Condition",
    "Evidence",
    "always_ask",
    "autonomy_row",
    "change_level",
    "controls",
    "dark_bar",
    "effective_level",
    "exception_only_bar",
    "fuse_cause",
    "gather",
    "inbox_items",
    "next_conditions",
    "next_level",
    "propose",
    "record_security_work",
    "trip_fuse",
    "trip_fuses_where",
]

logger = logging.getLogger(__name__)

Level = Literal["supervised", "exception_only", "dark"]
SUPERVISED: Level = "supervised"
EXCEPTION_ONLY: Level = "exception_only"
DARK: Level = "dark"
LEVELS: tuple[Level, ...] = (SUPERVISED, EXCEPTION_ONLY, DARK)
#: The actor of an automatic drop.
FUSE = "fuse"
#: The rolling window of the bar; a revert counts for this long after landing (#196).
WINDOW = timedelta(days=30)
FUSE_WINDOW = timedelta(days=7)
QUIET_AFTER_FUSE = timedelta(days=14)
#: How long a fuse trip stays in the inbox as news.
TRIP_SHOWN_FOR = timedelta(days=1)
#: The gates policy may approve (ADR-0021).
POLICY_GATES = ("spec", "plan", "pr")
MIN_GATE_DECISIONS = MIN_DECISIONS
MIN_GATE_BOUND = MIN_BOUND


class AutonomyRefused(ValueError):
    """The change of level is not allowed now; the message says why."""


class Condition(BaseModel):
    """One condition of the next level's bar, with what was measured."""

    name: str
    #: ``None`` when the input is missing or not measured yet: then it is not met.
    value: bool | float | None
    #: The bar, for a person: ``<= 0.05``, ``>= 50``, ``true``.
    target: str
    passed: bool
    detail: str | None = None


def _at_most(name: str, value: float | None, limit: float, detail: str | None = None) -> Condition:
    passed = value is not None and value <= limit
    return Condition(name=name, value=value, target=f"<= {limit:g}", passed=passed, detail=detail)


def _at_least(name: str, value: float | None, low: float, detail: str | None = None) -> Condition:
    passed = value is not None and value >= low
    return Condition(name=name, value=value, target=f">= {low:g}", passed=passed, detail=detail)


def _is(name: str, value: bool | None, wanted: bool, detail: str | None = None) -> Condition:
    target = "true" if wanted else "false"
    return Condition(name=name, value=value, target=target, passed=value is wanted, detail=detail)


@dataclass(frozen=True)
class Evidence:
    """What the bars are computed from, for one repository; ``None`` is not measured."""

    settled_governed_changes: int | None = None
    audited_changes: int | None = None
    #: Per audited gate (#403): ``(audited, false accepts)``.
    gate_audits: dict[str, tuple[int, int]] = field(default_factory=dict)
    revert_rate: float | None = None
    revert_rate_provisional: bool | None = None
    failed_verdict_share: float | None = None
    unmeasured_verdict_share: float | None = None
    #: Per policy gate (#615): ``(decisions, agreed)``.
    agreement: dict[str, tuple[int, int]] = field(default_factory=dict)
    estimate_miss_share: float | None = None
    canary_restore_rehearsed: bool | None = None
    ready: bool | None = None
    open_security_work: bool | None = None
    days_at_exception_only: float | None = None
    human_touch_rate: float | None = None
    person_wait_share: float | None = None
    exceptions_per_100_runs: float | None = None
    pages_per_week: float | None = None
    failed_repaired_share: float | None = None
    benchmark_regression: bool | None = None
    within_autonomy_budget: bool | None = None
    fuse_tripped_recently: bool | None = None


def exception_only_bar(ev: Evidence) -> list[Condition]:
    """The bar from ``supervised`` to ``exception_only``, over the rolling window."""
    conditions = [
        _at_least("settled_governed_changes", ev.settled_governed_changes, 50),
        _at_least("audited_changes", ev.audited_changes, 30),
    ]
    if not ev.gate_audits:
        conditions.append(
            _at_most("false_accept_upper_bound", None, 0.05, "no gate's change was audited")
        )
    for gate, (audited, false_accepts) in sorted(ev.gate_audits.items()):
        upper = 1 - agreement_lower_bound(audited - false_accepts, audited)
        conditions.append(_at_most(f"false_accept_upper_bound:{gate}", upper, 0.05))
    conditions += [
        _at_most("revert_rate", ev.revert_rate, 0.05),
        _is("revert_rate_provisional", ev.revert_rate_provisional, False),
        _at_most("failed_verdict_share", ev.failed_verdict_share, 0.05),
        _at_most("unmeasured_verdict_share", ev.unmeasured_verdict_share, 0.2),
    ]
    for gate in POLICY_GATES:
        decisions, agreed = ev.agreement.get(gate, (0, 0))
        bound = agreement_lower_bound(agreed, decisions) if decisions else None
        conditions += [
            _at_least(f"agreement_decisions:{gate}", decisions, MIN_GATE_DECISIONS),
            _at_least(f"agreement_lower_bound:{gate}", bound, MIN_GATE_BOUND),
        ]
    return [
        *conditions,
        _at_most("estimate_miss_share", ev.estimate_miss_share, 0.02),
        _is(
            "canary_restore_rehearsed",
            ev.canary_restore_rehearsed,
            True,
            "no rehearsal of a canary restore is recorded yet",
        ),
        _is("ready", ev.ready, True),
        _is("open_security_work", ev.open_security_work, False),
    ]


def dark_bar(ev: Evidence) -> list[Condition]:
    """The bar from ``exception_only`` to ``dark``."""
    return [
        _at_least("days_at_exception_only", ev.days_at_exception_only, 30),
        _at_most("human_touch_rate", ev.human_touch_rate, 0.1),
        _at_most("person_wait_share", ev.person_wait_share, 0.1),
        _at_most("exceptions_per_100_runs", ev.exceptions_per_100_runs, 5, "measured by #625"),
        _at_most("pages_per_week", ev.pages_per_week, 1, "measured by #625"),
        _at_least("failed_repaired_share", ev.failed_repaired_share, 0.8, "measured by #629"),
        _is("benchmark_regression", ev.benchmark_regression, False, "measured by #627"),
        _is("within_autonomy_budget", ev.within_autonomy_budget, True, "no autonomy budget yet"),
        _is("fuse_tripped_recently", ev.fuse_tripped_recently, False),
        # #609: no promotion above supervised for a repository that is not ready.
        _is("ready", ev.ready, True),
    ]


def next_level(level: str) -> Level | None:
    index = LEVELS.index(level)
    return LEVELS[index + 1] if index + 1 < len(LEVELS) else None


def next_conditions(ev: Evidence, level: str) -> list[Condition]:
    """The bar for the level after ``level``; empty at ``dark``."""
    if level == SUPERVISED:
        return exception_only_bar(ev)
    return dark_bar(ev) if level == EXCEPTION_ONLY else []


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def autonomy_row(session: Session, connection: RepositoryConnection) -> RepositoryAutonomy:
    """The repository's row, made at ``supervised`` on first use.

    shortcut: only the whole repository (``path_area`` ``""``) has a level yet; read
    areas here once a consumer asks per path.
    """
    row = session.scalar(
        select(RepositoryAutonomy).where(
            RepositoryAutonomy.repository_connection_id == connection.id,
            RepositoryAutonomy.path_area == "",
        )
    )
    if row is None:
        row = RepositoryAutonomy(
            workspace_id=connection.workspace_id,
            repository_connection_id=connection.id,
            path_area="",
            level=SUPERVISED,
            level_since=datetime.now(UTC),
            history=[],
        )
        session.add(row)
        session.flush()
    return row


def gather(
    session: Session,
    row: RepositoryAutonomy,
    repository: str,
    metrics: SqlFactoryMetricsReader,
    *,
    now: datetime,
    ready: bool | None,
) -> Evidence:
    """The evidence on ``repository`` over the window ending ``now``."""
    ws, since, name = row.workspace_id, now - WINDOW, repository.lower()
    outcomes = session.execute(
        select(ChangeOutcome.id, AgentRun.workflow_run_id)
        .join(AgentRun, AgentRun.id == ChangeOutcome.agent_run_id)
        .where(
            ChangeOutcome.workspace_id == ws,
            func.lower(ChangeOutcome.repo_full_name) == name,
            ChangeOutcome.outcome_at >= since,
            ChangeOutcome.outcome_at < now,
            AgentRun.workflow_run_id.is_not(None),
        )
    ).all()
    flows = {o.workflow_run_id for o in outcomes}
    audits = list(
        session.scalars(
            select(ChangeAudit).where(
                ChangeAudit.workspace_id == ws, ChangeAudit.workflow_run_id.in_(flows)
            )
        )
    )
    verdicts = list(
        session.scalars(
            select(ChangeVerdict.verdict).where(
                ChangeVerdict.workspace_id == ws,
                ChangeVerdict.change_outcome_id.in_({o.id for o in outcomes}),
                ChangeVerdict.verdict != "pending",
            )
        )
    )
    # Changes that landed a full revert period ago, so none of them is provisional.
    reverts = metrics.report(
        workspace_id=ws, since=since - WINDOW, until=since, repository=repository, now=now
    ).revert_rate
    judged = next(
        (a for a in agreement(session, ws, since=since) if a.repository.lower() == name), None
    )
    ev = Evidence(
        settled_governed_changes=len(outcomes),
        audited_changes=sum(a.would_accept is not None for a in audits),
        gate_audits={
            gate: (accuracy.audited, accuracy.false_accepts)
            for gate, accuracy in gate_report(audits).items()
            if accuracy.audited
        },
        revert_rate=reverts.value,
        revert_rate_provisional=reverts.provisional if reverts.available else None,
        failed_verdict_share=verdicts.count("failed") / len(verdicts) if verdicts else None,
        unmeasured_verdict_share=verdicts.count("unmeasured") / len(verdicts) if verdicts else None,
        agreement={g.gate: (g.decisions, g.agreed) for g in judged.gates} if judged else {},
        estimate_miss_share=judged.estimate_misses / judged.estimates
        if judged and judged.estimates
        else None,
        ready=ready,
        open_security_work=row.open_security_work,
        fuse_tripped_recently=any(
            entry.get("actor") == FUSE
            and _utc(datetime.fromisoformat(entry["at"])) >= now - QUIET_AFTER_FUSE
            for entry in row.history
        ),
    )
    if row.level != EXCEPTION_ONLY:
        return ev
    people = metrics.report(workspace_id=ws, since=since, until=now, repository=repository, now=now)
    return replace(
        ev,
        days_at_exception_only=(now - _utc(row.level_since)) / timedelta(days=1),
        human_touch_rate=people.human_touch_rate.value,
        person_wait_share=people.person_wait_time.median_share,
    )


def _audit(
    session: Session,
    row: RepositoryAutonomy,
    action: str,
    details: dict[str, Any],
    *,
    actor_id: uuid.UUID | None = None,
    severity: AuditSeverity = AuditSeverity.INFO,
) -> None:
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=row.workspace_id,
            action=action,
            actor_id=actor_id,
            actor_type="user" if actor_id else "system",
            target_type="repository_connection",
            target_id=row.repository_connection_id,
            severity=severity.value,
            details=details,
        )
    )


def lock(session: Session, row: RepositoryAutonomy) -> None:
    """Hold ``row`` until commit and read it again, keeping this transaction's own changes."""
    session.flush()
    session.refresh(row, with_for_update=True)


def _set_level(
    session: Session,
    row: RepositoryAutonomy,
    to: Level,
    *,
    cause: str,
    actor: str,
    now: datetime,
    actor_id: uuid.UUID | None = None,
) -> None:
    """Move ``row`` to ``to``, clear any proposal and record it; the caller commits."""
    entry = {"from": row.level, "to": to, "cause": cause, "actor": actor, "at": now.isoformat()}
    row.history = [*row.history, entry]
    if to != row.level:
        row.level, row.level_since = to, now
    row.proposed_level = row.proposed_at = None
    severity = AuditSeverity.CRITICAL if actor == FUSE else AuditSeverity.WARNING
    _audit(session, row, "autonomy.level_changed", entry, actor_id=actor_id, severity=severity)


def propose(
    session: Session, row: RepositoryAutonomy, conditions: list[Condition], *, now: datetime
) -> bool:
    """Open a proposal for the next level when every condition passes; the caller commits."""
    to = next_level(row.level)
    if to is None or row.proposed_level is not None or not conditions:
        return False
    if not all(c.passed for c in conditions):
        return False
    row.proposed_level, row.proposed_at = to, now
    _audit(session, row, "autonomy.proposed", {"from": row.level, "to": to})
    return True


def change_level(
    session: Session,
    row: RepositoryAutonomy,
    to: Level,
    *,
    actor_id: uuid.UUID,
    reason: str,
    conditions: Callable[[], list[Condition]],
    now: datetime | None = None,
) -> None:
    """An admin's lowering, or their confirmation of the pending proposal; commits.

    A raise needs the proposal for exactly ``to`` and the bar met still, as
    ``conditions`` computes it now. Raises :class:`AutonomyRefused` otherwise.
    """
    now = now or datetime.now(UTC)
    lock(session, row)  # a fuse trip in between wins
    current = LEVELS.index(row.level)
    if LEVELS.index(to) == current:
        raise AutonomyRefused(f"the repository is {row.level} already")
    if LEVELS.index(to) > current:
        if row.proposed_level != to or to != next_level(row.level):
            raise AutonomyRefused(f"there is no pending proposal to raise the level to {to}")
        connection = session.get(RepositoryConnection, row.repository_connection_id)
        assert connection is not None  # the row cascades with its connection
        if autonomy_stopped(session, row.workspace_id, [connection.name]):
            raise AutonomyRefused("the factory is paused or stopped for this repository")
        if cause := fuse_cause(session, row, connection.name, now=now):
            raise AutonomyRefused(f"the fuse would trip: {cause}")
        if hold := promotion_hold(session, row.workspace_id):
            raise AutonomyRefused(f"promotion is held: {hold}")
        failing = [c.name for c in conditions() if not c.passed]
        if failing:
            raise AutonomyRefused(f"the bar is not met now: {', '.join(failing)}")
    _set_level(session, row, to, cause=reason, actor=f"user:{actor_id}", now=now, actor_id=actor_id)
    session.commit()


def trip_fuse(session: Session, row: RepositoryAutonomy, cause: str, *, now: datetime) -> bool:
    """Drop ``row`` to ``supervised`` and withdraw its proposal; the caller commits.

    ``False`` when there was nothing to drop.
    """
    lock(session, row)
    if row.level == SUPERVISED and row.proposed_level is None:
        return False
    _set_level(session, row, SUPERVISED, cause=cause, actor=FUSE, now=now)
    raise_page(
        session,
        row.workspace_id,
        ExceptionReason.FUSE_TRIPPED,
        key=f"fuse:{row.id}:{now.isoformat()}",
        link="/inbox",
    )
    # A pause reason is a person's text: one line, so it cannot forge another entry.
    one_line = cause.replace("\r", " ").replace("\n", " ")
    logger.critical(
        "autonomy fuse tripped on repository %s: %s", row.repository_connection_id, one_line
    )
    return True


def trip_fuses_where(
    session: Session,
    workspace_id: uuid.UUID | None,
    repository_connection_id: uuid.UUID | None,
    cause: str,
) -> int:
    """Trip the fuse of every repository a pause or stop covers; the caller commits."""
    query = select(RepositoryAutonomy)
    if workspace_id is not None:
        query = query.where(RepositoryAutonomy.workspace_id == workspace_id)
    if repository_connection_id is not None:
        query = query.where(RepositoryAutonomy.repository_connection_id == repository_connection_id)
    now = datetime.now(UTC)
    return sum(trip_fuse(session, row, cause, now=now) for row in session.scalars(query))


def fuse_cause(
    session: Session, row: RepositoryAutonomy, repository: str, *, now: datetime
) -> str | None:
    """Why the fuse must trip on ``repository`` now, or ``None``.

    Two reverts or ``failed`` verdicts of policy-approved changes in 7 days trip it.
    A policy approval of the PR gate counts, as does integration by the queue
    under a standing authorisation (#195). Count each change only once.
    """
    since = now - FUSE_WINDOW
    entry = IntegrationQueueEntry
    approved = select(entry.pr_number).where(
        entry.workspace_id == row.workspace_id,
        func.lower(entry.repository) == repository.lower(),
        entry.state == "integrated",
        entry.authorisation_id.is_not(None),
    )
    gate = ApprovalRequest
    policy_builders = (
        select(AgentRun.id)
        .join(gate, gate.workflow_run_id == AgentRun.workflow_run_id)
        .where(
            AgentRun.workspace_id == row.workspace_id,
            gate.workspace_id == row.workspace_id,
            gate.gate == ApprovalGate.PR,
            gate.status == ApprovalStatus.APPROVED,
            gate.decided_by_id.is_(None),
            gate.payload["policy_decider"].as_string().is_not(None),
        )
    )
    failed = select(ChangeVerdict.change_outcome_id).where(
        ChangeVerdict.workspace_id == row.workspace_id,
        ChangeVerdict.verdict == "failed",
        ChangeVerdict.decided_at >= since,
    )
    bad = session.scalar(
        select(func.count())
        .select_from(ChangeOutcome)
        .where(
            ChangeOutcome.workspace_id == row.workspace_id,
            func.lower(ChangeOutcome.repo_full_name) == repository.lower(),
            or_(
                ChangeOutcome.pr_number.in_(approved),
                ChangeOutcome.agent_run_id.in_(policy_builders),
            ),
            or_(ChangeOutcome.reverted_at >= since, ChangeOutcome.id.in_(failed)),
        )
    )
    if (bad or 0) >= 2:
        return f"{bad} policy-approved changes were reverted or failed in 7 days"
    return None


def record_security_work(
    session: Session, row: RepositoryAutonomy, *, open_work: bool, actor_id: uuid.UUID
) -> None:
    """An admin's record of open critical or high security work; open work trips the fuse."""
    now = datetime.now(UTC)
    row.open_security_work = open_work
    row.security_recorded_by, row.security_recorded_at = f"user:{actor_id}", now
    _audit(session, row, "autonomy.security_work_recorded", {"open": open_work}, actor_id=actor_id)
    if open_work:
        trip_fuse(session, row, "open critical or high security work was recorded", now=now)
    session.commit()


def effective_level(
    session: Session, workspace_id: uuid.UUID, repository: str, *, for_update: bool = False
) -> Level:
    """The level ``repository`` runs at now: ``supervised`` while paused, stopped or overridden."""
    if autonomy_stopped(session, workspace_id, [repository]):
        return SUPERVISED
    query = (
        select(RepositoryAutonomy.level)
        .join(
            RepositoryConnection,
            RepositoryConnection.id == RepositoryAutonomy.repository_connection_id,
        )
        .where(
            RepositoryAutonomy.workspace_id == workspace_id,
            RepositoryAutonomy.path_area == "",
            RepositoryConnection.is_active.is_(True),
            func.lower(RepositoryConnection.name) == repository.lower(),
        )
    )
    # A decision holds the same row that a concurrent demotion or pause must update.
    level = session.scalar(query.with_for_update(of=RepositoryAutonomy) if for_update else query)
    return level if level in LEVELS else SUPERVISED


@dataclass(frozen=True)
class AutonomyControls:
    """What a level lets policy do on a repository (#615 stage 2, #623)."""

    level: Level
    #: The auto-approver decides the ``spec``, ``plan`` and ``pr`` gates; in shadow if not.
    gates_enforced: bool
    #: The highest class policy may approve alone; ``None``: a person approves every change.
    automatic_threshold: RiskClass | None
    #: A merged change policy approved may deploy under the standing authorisation.
    deploy_authorised: bool
    #: Classes whose deployments the policy file gates on a person.
    gated_deploys: frozenset[RiskClass] = frozenset()
    #: Classes whose changes the policy file says a person approves.
    approved_by_person: frozenset[RiskClass] = frozenset()

    def needs_person(self, risk_class: RiskClass) -> bool:
        return (
            self.automatic_threshold is None
            or RiskClass(risk_class) > self.automatic_threshold
            or RiskClass(risk_class) in self.approved_by_person
        )

    def deploys_alone(self, risk_class: RiskClass) -> bool:
        return (
            self.deploy_authorised
            and not self.needs_person(risk_class)
            and RiskClass(risk_class) not in self.gated_deploys
        )


def controls(level: Level, rules: RiskRules | None) -> AutonomyControls:
    """What ``level`` allows under ``rules``, the repository's policy; never more than it.

    Without enforcing risk rules, or at ``supervised``, a person decides everything.
    Above ``low`` always needs a person. Deploying alone is for ``dark`` only.
    """
    if level == SUPERVISED or rules is None or rules.enforcement != "enforcing":
        return AutonomyControls(level, False, None, False)
    return AutonomyControls(
        level,
        gates_enforced=True,
        automatic_threshold=min(rules.automatic_threshold, RiskClass.LOW),
        deploy_authorised=level == DARK,
        gated_deploys=frozenset(c for c, req in rules.classes.items() if req.deploy == "gated"),
        approved_by_person=frozenset(c for c, req in rules.classes.items() if req.approvals),
    )


def always_ask(rules: RiskRules | None) -> list[str]:
    """The policy's rules that keep a person in the loop at every level, in words."""
    asks = ["high and critical changes always need a person"]
    if rules is None:
        return [*asks, "no readable risk_rules: every change needs a person"]
    if rules.enforcement != "enforcing":
        asks.append("risk_rules are in shadow: every change needs a person")
    asks.append(f"changes above {min(rules.automatic_threshold, RiskClass.LOW)} need a person")
    for risk_class, req in sorted(rules.classes.items()):
        if req.approvals:
            asks.append(f"{risk_class} changes need {req.approvals} approval(s)")
        if req.deploy == "gated":
            asks.append(f"{risk_class} deployments wait for a person")
    for rule_id, rule in zip(rules.rule_ids(), rules.derive, strict=True):
        if rule.risk_class > RiskClass.LOW:
            asks.append(f"rule {rule_id}: {', '.join(rule.paths)} is at least {rule.risk_class}")
    return asks


def inbox_items(session: Session, workspace_id: uuid.UUID) -> list[InboxItem]:
    """Pending proposals, and fuse trips of the last day, for an admin's inbox."""
    now = datetime.now(UTC)
    rows: Iterable[tuple[RepositoryAutonomy, str]] = session.execute(
        select(RepositoryAutonomy, RepositoryConnection.name)
        .join(
            RepositoryConnection,
            RepositoryConnection.id == RepositoryAutonomy.repository_connection_id,
        )
        .where(RepositoryAutonomy.workspace_id == workspace_id)
    ).tuples()
    items = []
    for row, name in rows:
        if row.proposed_level and row.proposed_at:
            proposed_at = _utc(row.proposed_at)
            items.append(
                InboxItem(
                    id=f"autonomy:{row.id}:proposal:{proposed_at.isoformat()}",
                    kind="autonomy_proposal",
                    exception=ExceptionReason.AUTONOMY_PROPOSAL,
                    title=f"Promote {name} to {row.proposed_level}",
                    reason="It meets the bar for the next level. Only an admin can confirm it.",
                    urgency="normal",
                    waiting_since=proposed_at,
                    link="/settings/repositories",
                )
            )
        last = row.history[-1] if row.history else None
        if last and last.get("actor") == FUSE:
            at = _utc(datetime.fromisoformat(last["at"]))
            if at >= now - TRIP_SHOWN_FOR:
                items.append(
                    InboxItem(
                        id=f"autonomy:{row.id}:fuse:{at.isoformat()}",
                        kind="autonomy_lowered",
                        exception=ExceptionReason.FUSE_TRIPPED,
                        title=f"{name} dropped to supervised",
                        reason=str(last.get("cause")),
                        urgency="blocking",
                        waiting_since=at,
                        link="/settings/repositories",
                    )
                )
    return items
