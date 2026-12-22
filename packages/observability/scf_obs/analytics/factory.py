"""The factory metrics (spec 005 FR-002 to FR-010, #196; people's part in them, #611).

:func:`compute_factory_metrics` is the written formula of
``docs/metrics/factory-metrics.md`` over in-memory :class:`Attempt` records and
nothing else. :class:`SqlFactoryMetricsReader` builds those records for one
workspace from ``agent_run``, ``change_outcome``, ``run_intervention``,
``approval_request``, ``sub_agent_run`` and ``cost_event``.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pydantic import BaseModel

from scf_obs.analytics.exceptions import RepositoryExceptions, repository_exceptions
from scf_obs.analytics.human import human_evidence

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

__all__ = [
    "Attempt",
    "CostMetric",
    "CycleTimeMetric",
    "FactoryMetric",
    "FactoryMetricsReport",
    "HumanTouchMetric",
    "PersonWaitMetric",
    "RepositoryPeopleMetrics",
    "RevertMetric",
    "SqlFactoryMetricsReader",
    "compute_factory_metrics",
]

#: How long after landing a revert still counts (FR-005), and the provisional age.
OBSERVATION_DAYS = 30
#: The window a request without ``since`` covers, ending at ``until``.
DEFAULT_WINDOW_DAYS = 30

LANDED = "landed"
#: ``agent_run.role`` of a run that builds a change (the column's default).
PRIMARY_ROLE = "primary"
#: The intervention kinds of FR-006.
GATE_DECISION = "gate_decision"
REVIEW_CHANGES_REQUESTED = "review_changes_requested"
FOREIGN_COMMIT = "foreign_commit"
ESCALATED = "escalated"
#: A person's review that requests no changes: a touch (#611), not an intervention.
REVIEW_COMMENT = "review_comment"

NO_SETTLED = "no settled attempt in the window"
NO_LANDED = "no landed change in the window"
NOT_KNOWN = "not known for any landed change in the window"
NO_WORKED = "no landed change in the window has worked"


@dataclass(frozen=True)
class Attempt:
    """One top-level agent run and what it caused (FR-002)."""

    run_id: UUID
    created_at: datetime
    #: When the run reached a terminal status; ``None`` while it runs.
    ended_at: datetime | None
    #: It opened a pull request.
    produced_change: bool
    #: ``landed`` | ``closed`` once the pull request has a final outcome.
    outcome: str | None
    outcome_at: datetime | None
    reverted_at: datetime | None = None
    #: One kind per intervention.
    interventions: tuple[str, ...] = ()
    #: The run's priced cost plus its sub-agent runs'.
    cost_usd: Decimal = Decimal(0)
    cost_events: int = 0
    unpriced_cost_events: int = 0
    #: Tokens the ledger recorded on the unpriced events (#229).
    unpriced_tokens: int = 0
    #: The board task and workflow run the attempt belongs to (#229).
    task_id: UUID | None = None
    workflow_run_id: UUID | None = None
    #: One kind per human act on the landed change (#611); ``None`` when not read.
    touches: tuple[str, ...] | None = None
    #: How long the change's run waited on a person; ``None`` when not known.
    person_wait_seconds: float | None = None
    #: When the change's run started: its workflow run's creation, when it has one.
    started_at: datetime | None = None
    repository: str | None = None
    #: The landed change worked in production (#228's verdict).
    worked: bool = False

    @property
    def settled_at(self) -> datetime | None:
        """Terminal, and its change (if any) has a final outcome; else ``None``."""
        if self.ended_at is None:
            return None
        if not self.produced_change:
            return self.ended_at
        if self.outcome_at is None:
            return None
        return max(self.ended_at, self.outcome_at)


class FactoryMetric(BaseModel):
    """One metric with what it was computed from (FR-008)."""

    value: float | None
    numerator: float | None
    denominator: int
    sample_size: int
    available: bool
    #: Why the value is not available.
    reason: str | None = None


class CostMetric(FactoryMetric):
    """Cost per merged or worked change, in USD, with the cost events it summed."""

    cost_events: int = 0
    #: Events with no price: counted here, their cost is unknown, never dropped.
    unpriced_cost_events: int = 0


class RevertMetric(FactoryMetric):
    observation_days: int = OBSERVATION_DAYS
    #: The window's newest landed change is younger than the observation period.
    provisional: bool = False


class CycleTimeMetric(FactoryMetric):
    """Creation to landing over landed attempts; ``value`` is the median."""

    median_seconds: float | None = None
    p90_seconds: float | None = None


class HumanTouchMetric(FactoryMetric):
    """Human acts per landed change; ``value`` is the mean."""

    zero_touch_changes: int = 0
    zero_touch_share: float | None = None
    #: The acts, by kind.
    by_kind: dict[str, int] = {}


class PersonWaitMetric(FactoryMetric):
    """Time a landed change's run waited on a person; ``value`` is the median share."""

    #: Shares of the time from the run's start to landing.
    median_share: float | None = None
    p90_share: float | None = None
    median_seconds: float | None = None
    p90_seconds: float | None = None
    #: Landed changes left out because their wait is not known.
    unknown: int = 0


class RepositoryPeopleMetrics(BaseModel):
    repository: str
    human_touch_rate: HumanTouchMetric
    person_wait_time: PersonWaitMetric


class FactoryMetricsReport(BaseModel):
    since: datetime
    until: datetime
    repository: str | None = None
    #: ``api`` | ``tracker`` when the report is filtered by how attempts started.
    source: str | None = None
    autonomous_merge_rate: FactoryMetric
    cost_per_merged_change: CostMetric
    cost_per_worked_change: CostMetric
    revert_rate: RevertMetric
    human_intervention_rate: FactoryMetric
    cycle_time: CycleTimeMetric
    human_touch_rate: HumanTouchMetric
    person_wait_time: PersonWaitMetric
    #: The last two for each repository with a landed change, by name.
    by_repository: list[RepositoryPeopleMetrics] = []
    #: How often runs stopped for a person, for each repository (#625).
    exceptions: list[RepositoryExceptions] = []


def _ratio(numerator: int, denominator: int, *, sample: int, reason: str) -> dict[str, Any]:
    available = denominator > 0
    return {
        "value": numerator / denominator if available else None,
        "numerator": numerator,
        "denominator": denominator,
        "sample_size": sample,
        "available": available,
        "reason": None if available else reason,
    }


def compute_factory_metrics(
    attempts: Iterable[Attempt],
    *,
    since: datetime,
    until: datetime,
    now: datetime,
    observation_days: int = OBSERVATION_DAYS,
) -> FactoryMetricsReport:
    """The metrics over the attempts that settled in ``[since, until)``."""
    settled = [a for a in attempts if (t := a.settled_at) is not None and since <= t < until]
    landed = [
        (a, a.outcome_at) for a in settled if a.outcome == LANDED and a.outcome_at is not None
    ]
    period = timedelta(days=observation_days)

    autonomous = sum(1 for a, _ in landed if not a.interventions)
    intervened = sum(1 for a in settled if a.interventions)
    reverted = sum(
        1 for a, at in landed if a.reverted_at is not None and a.reverted_at - at <= period
    )
    total_cost = sum((a.cost_usd for a in settled), Decimal(0))
    cycle = [(at - a.created_at).total_seconds() for a, at in landed]
    newest = max((at for _, at in landed), default=None)

    def cost_per(changes: int, reason: str) -> CostMetric:
        cost = _ratio(0, changes, sample=len(settled), reason=reason)
        cost |= {
            "numerator": float(total_cost),
            "value": float(total_cost / changes) if changes else None,
        }
        return CostMetric(
            **cost,
            cost_events=sum(a.cost_events for a in settled),
            unpriced_cost_events=sum(a.unpriced_cost_events for a in settled),
        )

    median = statistics.median(cycle) if cycle else None
    p90 = _p90(cycle) if cycle else None
    by_repository: dict[str, list[Attempt]] = defaultdict(list)
    for a, _ in landed:
        if a.repository is not None:
            by_repository[a.repository].append(a)
    return FactoryMetricsReport(
        since=since,
        until=until,
        autonomous_merge_rate=FactoryMetric(
            **_ratio(autonomous, len(settled), sample=len(settled), reason=NO_SETTLED)
        ),
        cost_per_merged_change=cost_per(len(landed), NO_LANDED),
        cost_per_worked_change=cost_per(sum(a.worked for a, _ in landed), NO_WORKED),
        revert_rate=RevertMetric(
            **_ratio(reverted, len(landed), sample=len(landed), reason=NO_LANDED),
            observation_days=observation_days,
            provisional=newest is not None and now - newest < period,
        ),
        human_intervention_rate=FactoryMetric(
            **_ratio(intervened, len(settled), sample=len(settled), reason=NO_SETTLED)
        ),
        cycle_time=CycleTimeMetric(
            **{
                **_ratio(0, len(landed), sample=len(landed), reason=NO_LANDED),
                "value": median,
                "numerator": None,
            },
            median_seconds=median,
            p90_seconds=p90,
        ),
        human_touch_rate=_human_touch_rate([a for a, _ in landed]),
        person_wait_time=_person_wait_time([a for a, _ in landed]),
        by_repository=[
            RepositoryPeopleMetrics(
                repository=name,
                human_touch_rate=_human_touch_rate(changes),
                person_wait_time=_person_wait_time(changes),
            )
            for name, changes in sorted(by_repository.items())
        ],
    )


def _human_touch_rate(landed: Sequence[Attempt]) -> HumanTouchMetric:
    read = [a.touches for a in landed if a.touches is not None]
    acts = Counter(kind for touches in read for kind in touches)
    zero = sum(1 for touches in read if not touches)
    return HumanTouchMetric(
        **_ratio(
            acts.total(), len(read), sample=len(read), reason=NOT_KNOWN if landed else NO_LANDED
        ),
        zero_touch_changes=zero,
        zero_touch_share=zero / len(read) if read else None,
        by_kind=dict(sorted(acts.items())),
    )


def _person_wait_time(landed: Sequence[Attempt]) -> PersonWaitMetric:
    waits, shares = [], []
    for a in landed:
        if a.person_wait_seconds is None or a.outcome_at is None:
            continue
        cycle = (a.outcome_at - (a.started_at or a.created_at)).total_seconds()
        waits.append(a.person_wait_seconds)
        shares.append(a.person_wait_seconds / cycle if cycle > 0 else 0.0)
    median = statistics.median(shares) if shares else None
    return PersonWaitMetric(
        **{
            **_ratio(0, len(waits), sample=len(waits), reason=NOT_KNOWN if landed else NO_LANDED),
            "value": median,
            "numerator": None,
        },
        median_share=median,
        p90_share=_p90(shares) if shares else None,
        median_seconds=statistics.median(waits) if waits else None,
        p90_seconds=_p90(waits) if waits else None,
        unknown=len(landed) - len(waits),
    )


def _p90(values: Sequence[float]) -> float:
    """The 90th percentile, linear between closest ranks (``method="inclusive"``)."""
    return statistics.quantiles(values, n=10, method="inclusive")[-1]


def _utc(value: datetime) -> datetime:
    """SQLite returns naive datetimes; every stored time is UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


class SqlFactoryMetricsReader:
    """Workspace-scoped factory metrics over the real tables (FR-009, FR-010)."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def report(
        self,
        *,
        workspace_id: UUID,
        since: datetime | None = None,
        until: datetime | None = None,
        repository: str | None = None,
        source: str | None = None,
        now: datetime | None = None,
    ) -> FactoryMetricsReport:
        now = _utc(now) if now is not None else datetime.now(UTC)
        until = _utc(until) if until is not None else now
        since = _utc(since) if since is not None else until - timedelta(days=DEFAULT_WINDOW_DAYS)
        attempts = self.attempts(
            workspace_id=workspace_id,
            since=since,
            until=until,
            repository=repository,
            source=source,
        )
        landed = [a.run_id for a in attempts if a.outcome == LANDED]
        with self._session_factory() as session:
            people = human_evidence(session, workspace_id, landed)
            exceptions = repository_exceptions(
                session,
                workspace_id,
                since=since,
                until=until,
                repository=repository,
                source=source,
            )
        attempts = [
            replace(
                a,
                touches=p.touches,
                person_wait_seconds=p.person_wait_seconds,
                started_at=p.started_at,
                repository=p.repository,
            )
            if (p := people.get(a.run_id)) is not None
            else a
            for a in attempts
        ]
        report = compute_factory_metrics(attempts, since=since, until=until, now=now)
        return report.model_copy(
            update={"repository": repository, "source": source, "exceptions": exceptions}
        )

    def attempts(
        self,
        *,
        workspace_id: UUID,
        since: datetime,
        until: datetime,
        repository: str | None = None,
        source: str | None = None,
    ) -> list[Attempt]:
        """Top-level runs that may have settled in the window, with their evidence."""
        from sqlalchemy import case, func, or_, select

        from scf_db.models import (
            AgentRun,
            ApprovalRequest,
            ApprovalStatus,
            ChangeOutcome,
            ChangeVerdict,
            CostEvent,
            RunIntervention,
            RunStatus,
            SubAgentRun,
            WorkflowRun,
        )

        done = [RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED]
        # A run inside a workflow run ends when its workflow run does: the workflow,
        # not the run, opens the pull request.
        ended = func.coalesce(
            WorkflowRun.completed_at,
            WorkflowRun.updated_at,
            AgentRun.completed_at,
            AgentRun.updated_at,
        )
        with self._session_factory() as session:
            parent_of: dict[UUID, UUID] = {
                child: parent
                for child, parent in session.execute(
                    select(SubAgentRun.agent_run_id, SubAgentRun.parent_agent_run_id).where(
                        SubAgentRun.workspace_id == workspace_id,
                        SubAgentRun.agent_run_id.is_not(None),
                    )
                )
                if child is not None
            }
            # settled_at = max(ended, outcome_at): in the window only if both are
            # before ``until`` and either is at or after ``since``.
            # shortcut: the repository and source filters run in Python over this
            # window's runs; push them into SQL if a window grows past a few thousand.
            rows = [
                (run, outcome, flow)
                for run, outcome, flow in session.execute(
                    select(AgentRun, ChangeOutcome, WorkflowRun)
                    .outerjoin(ChangeOutcome, ChangeOutcome.agent_run_id == AgentRun.id)
                    .outerjoin(WorkflowRun, WorkflowRun.id == AgentRun.workflow_run_id)
                    .where(
                        AgentRun.workspace_id == workspace_id,
                        # A governed run's verifier and reviewer runs are checks, not attempts.
                        AgentRun.role == PRIMARY_ROLE,
                        AgentRun.status.in_([*done, RunStatus.ESCALATED]),
                        or_(WorkflowRun.id.is_(None), WorkflowRun.status.in_(done)),
                        ended < until,
                        or_(ChangeOutcome.outcome_at.is_(None), ChangeOutcome.outcome_at < until),
                        or_(ended >= since, ChangeOutcome.outcome_at >= since),
                    )
                )
                if run.id not in parent_of
                and _matches(run.inputs, outcome, repository=repository, source=source)
            ]
            ids = {run.id for run, _, _ in rows}
            worked = set(
                session.scalars(
                    select(ChangeVerdict.change_outcome_id).where(
                        ChangeVerdict.workspace_id == workspace_id,
                        ChangeVerdict.verdict == "worked",
                        ChangeVerdict.change_outcome_id.in_(
                            {outcome.id for _, outcome, _ in rows if outcome is not None}
                        ),
                    )
                )
            )
            # The workflow delivers its newest builder run's branch (``_latest_agent_run``).
            newest = dict(
                session.execute(
                    select(AgentRun.workflow_run_id, func.max(AgentRun.created_at))
                    .where(
                        AgentRun.workflow_run_id.in_({f.id for _, _, f in rows if f is not None}),
                        AgentRun.role == PRIMARY_ROLE,
                    )
                    .group_by(AgentRun.workflow_run_id)
                ).all()
            )

            def root(run_id: UUID) -> UUID:
                for _ in range(len(parent_of) + 1):  # bounded: a cycle cannot loop forever
                    if run_id not in parent_of:
                        break
                    run_id = parent_of[run_id]
                return run_id

            members = ids | {child for child in parent_of if root(child) in ids}
            cost: dict[UUID, list[Any]] = defaultdict(lambda: [Decimal(0), 0, 0, 0])
            unpriced_tokens = case(
                (
                    CostEvent.price_id.is_(None),
                    CostEvent.prompt_tokens + CostEvent.completion_tokens,
                ),
                else_=0,
            )
            for run_id, total, events, priced, tokens in session.execute(
                select(
                    CostEvent.agent_run_id,
                    func.sum(CostEvent.cost_usd),
                    func.count(CostEvent.id),
                    func.count(CostEvent.price_id),
                    func.sum(unpriced_tokens),
                )
                .where(CostEvent.workspace_id == workspace_id, CostEvent.agent_run_id.in_(members))
                .group_by(CostEvent.agent_run_id)
            ):
                if run_id is None:  # the query already leaves these out
                    continue
                entry = cost[root(run_id)]
                entry[0] += Decimal(str(total or 0))
                entry[1] += events
                entry[2] += events - priced
                entry[3] += int(tokens or 0)

            kinds: dict[UUID, list[str]] = defaultdict(list)
            for run_id, kind in session.execute(
                select(RunIntervention.agent_run_id, RunIntervention.kind).where(
                    RunIntervention.workspace_id == workspace_id,
                    RunIntervention.agent_run_id.in_(members),
                    RunIntervention.kind.in_((REVIEW_CHANGES_REQUESTED, FOREIGN_COMMIT)),
                )
            ):
                kinds[root(run_id)].append(kind)

            by_workflow: dict[UUID, list[UUID]] = defaultdict(list)
            for run, _, _ in rows:
                if run.workflow_run_id is not None:
                    by_workflow[run.workflow_run_id].append(run.id)
            for gate_run_id, gate_workflow_id in session.execute(
                select(ApprovalRequest.agent_run_id, ApprovalRequest.workflow_run_id).where(
                    ApprovalRequest.workspace_id == workspace_id,
                    ApprovalRequest.status.in_(
                        [ApprovalStatus.REJECTED, ApprovalStatus.CHANGES_REQUESTED]
                    ),
                    or_(
                        ApprovalRequest.agent_run_id.in_(members),
                        ApprovalRequest.workflow_run_id.in_(list(by_workflow)),
                    ),
                )
            ):
                if gate_run_id is not None and gate_run_id in members:
                    targets = [root(gate_run_id)]
                else:
                    targets = by_workflow.get(gate_workflow_id, [])  # type: ignore[arg-type]
                for target in targets:
                    kinds[target].append(GATE_DECISION)

        attempts = []
        for run, outcome, flow in rows:
            spent, events, unpriced, tokens = cost.get(run.id, (Decimal(0), 0, 0, 0))
            run_kinds = kinds.get(run.id, [])
            if run.status == RunStatus.ESCALATED:
                run_kinds = [*run_kinds, ESCALATED]
            end: Any = flow if flow is not None else run
            reverted = outcome.reverted_at if outcome is not None else None
            attempts.append(
                Attempt(
                    run_id=run.id,
                    created_at=_utc(run.created_at),
                    ended_at=_utc(end.completed_at or end.updated_at),
                    produced_change=outcome is not None
                    or _has_pr((run.output or {}).get("artifacts"))
                    or (
                        flow is not None
                        and _has_pr(flow.context)
                        and newest.get(flow.id) == run.created_at
                    ),
                    outcome=outcome.outcome if outcome is not None else None,
                    outcome_at=_utc(outcome.outcome_at) if outcome is not None else None,
                    reverted_at=_utc(reverted) if reverted is not None else None,
                    interventions=tuple(run_kinds),
                    cost_usd=spent,
                    cost_events=events,
                    unpriced_cost_events=unpriced,
                    unpriced_tokens=tokens,
                    task_id=run.task_id or _task_of(run.inputs),
                    workflow_run_id=run.workflow_run_id,
                    worked=outcome is not None and outcome.id in worked,
                )
            )
        return attempts


def _context(inputs: Any) -> dict[str, Any]:
    context = inputs.get("context") if isinstance(inputs, dict) else None
    return context if isinstance(context, dict) else {}


def _task_of(inputs: Any) -> UUID | None:
    """The board task the run's objective names; a direct run sets no ``task_id`` column."""
    raw = inputs.get("task_id") if isinstance(inputs, dict) else None
    try:
        return UUID(str(raw)) if raw else None
    except ValueError:
        return None


def _has_pr(holder: Any) -> bool:
    """A run's artifacts or a workflow run's context name an opened pull request."""
    pull_request = holder.get("pull_request") if isinstance(holder, dict) else None
    return isinstance(pull_request, dict) and pull_request.get("number") is not None


def _matches(inputs: Any, outcome: Any, *, repository: str | None, source: str | None) -> bool:
    """FR-010: the attempt's repository and how it started (``api`` or ``tracker``)."""
    context = _context(inputs)
    if repository is not None:
        repo = outcome.repo_full_name if outcome is not None else context.get("repo_full_name")
        if not isinstance(repo, str) or repo.casefold() != repository.casefold():
            return False
    # A tracker dispatch carries its tracker reference as the server-set source.
    started = "tracker" if context.get("source") else "api"
    return source is None or source == started
