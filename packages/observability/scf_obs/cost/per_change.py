"""Itemised cost per delivered change (#229, spec 010 FR-001 to FR-004).

A delivered change is a pull request that landed: a ``change_outcome`` row with
outcome ``landed``, the change identity #196 records. Its cost is built from
#196's attempts (:meth:`SqlFactoryMetricsReader.attempts`), so per-change figures
reconcile with "cost per merged change" (design section 4):

* **model usage**: the ledger cost of the attempts that produced it, that is its
  run and the earlier runs of the same workflow run, each with its sub-agent runs;
* **rework**: the ledger cost of later attempts on the same task or the same pull
  request, started after it first landed, that delivered no change of their own.
  Known limit: a follow-up fix filed under a new task is not attributed to it;
* **review**: elapsed time from each decided approval request on its runs or its
  workflow run to the decision, a duration and never money;
* **CI compute**: not measured. SCF reads CI status but holds no billable duration.

A component SCF cannot measure is marked ``not_measured`` and left out of the
total, never reported as zero. Unpriced ledger entries (local CLIs) add nothing to
any total; their calls and tokens are reported apart, and ``excludes_unpriced``
says the total leaves them out. No field identifies a person.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import BaseModel

from scf_obs.analytics.factory import (
    DEFAULT_WINDOW_DAYS,
    LANDED,
    Attempt,
    SqlFactoryMetricsReader,
    _task_of,
    _utc,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

__all__ = [
    "Change",
    "ChangeCost",
    "ChangeCostReport",
    "CostComponent",
    "ReviewTime",
    "SqlChangeCostReader",
    "UnpricedUsage",
    "itemise",
]

#: The start of every change's history: rework can follow a landing by any time.
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
CI_NOT_MEASURED = "SCF holds no billable CI duration"
NO_REVIEW = "no decided approval request"


@dataclass(frozen=True)
class Change:
    """One delivered change: the landed pull request of the attempt ``run_id``."""

    change_id: UUID
    run_id: UUID
    repo_full_name: str
    pr_number: int
    landed_at: datetime
    task_id: UUID | None = None
    workflow_run_id: UUID | None = None


class CostComponent(BaseModel):
    status: Literal["measured", "not_measured"] = "measured"
    #: ``None`` exactly when not measured.
    cost_usd: Decimal | None = Decimal(0)
    reason: str | None = None


class ReviewTime(BaseModel):
    status: Literal["measured", "not_measured"] = "measured"
    #: Summed request-to-decision time; ``None`` when not measured.
    elapsed_seconds: float | None = None
    decided_requests: int = 0
    reason: str | None = None


class UnpricedUsage(BaseModel):
    """Calls with no price, and the tokens the ledger recorded for them."""

    calls: int = 0
    estimated_tokens: int = 0


class ChangeCost(BaseModel):
    change_id: UUID
    repo_full_name: str
    pr_number: int
    task_id: UUID | None = None
    landed_at: datetime
    #: Model usage plus rework; the components marked not measured are left out.
    total_usd: Decimal
    model_usage: CostComponent
    rework: CostComponent
    ci_compute: CostComponent
    review: ReviewTime
    unpriced: UnpricedUsage
    #: The total leaves out unpriced usage this change had.
    excludes_unpriced: bool = False


class ChangeCostReport(BaseModel):
    """Per-change cost for a workspace or project, over attempts settled in a window."""

    project_id: UUID | None = None
    since: datetime
    until: datetime
    changes: list[ChangeCost]
    #: The cost of the window's attempts that delivered no change.
    undelivered_usd: Decimal
    #: Every change's total plus ``undelivered_usd``: #196's cost numerator.
    total_usd: Decimal
    unpriced: UnpricedUsage
    excludes_unpriced: bool = False


PullRequest = tuple[str, int]


def _attribute(
    attempts: Sequence[Attempt],
    changes: Sequence[Change],
    pull_requests: Mapping[UUID, PullRequest],
) -> dict[UUID, tuple[str, UUID | None]]:
    """Each attempt's ``(component, change_id)``: ``model_usage``, ``rework`` or undelivered.

    Every attempt goes to exactly one place, so nothing is counted twice.
    """
    by_run = {change.run_id: change for change in changes}
    by_workflow = {c.workflow_run_id: c for c in changes if c.workflow_run_id is not None}
    landed = sorted(changes, key=lambda c: c.landed_at)
    out: dict[UUID, tuple[str, UUID | None]] = {}
    for attempt in attempts:
        own = by_run.get(attempt.run_id)
        flow = by_workflow.get(attempt.workflow_run_id) if attempt.workflow_run_id else None
        if own is None and flow is not None and attempt.created_at <= flow.landed_at:
            own = flow
        if own is not None:
            out[attempt.run_id] = ("model_usage", own.change_id)
            continue
        earlier = [
            c
            for c in landed
            if c.landed_at < attempt.created_at
            and (
                (attempt.task_id is not None and c.task_id == attempt.task_id)
                or pull_requests.get(attempt.run_id) == _pr(c)
            )
        ]
        out[attempt.run_id] = (
            ("rework", earlier[-1].change_id) if earlier else ("undelivered", None)
        )
    return out


def _pr(change: Change) -> PullRequest:
    return change.repo_full_name.casefold(), change.pr_number


def itemise(
    attempts: Iterable[Attempt],
    changes: Sequence[Change],
    *,
    reviews: Mapping[UUID, Sequence[timedelta]],
    pull_requests: Mapping[UUID, PullRequest] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> tuple[list[ChangeCost], Decimal, UnpricedUsage]:
    """Per-change cost, the undelivered cost and the unpriced volume of the attempts.

    Attribution looks at every attempt; the sums count only those settled in
    ``[since, until)``, the same selection as #196's metrics. ``reviews`` holds each
    change's request-to-decision waits; ``pull_requests`` each attempt's pull request.
    """
    attempts = list(attempts)
    ordered = sorted(attempts, key=lambda a: a.created_at)
    assigned = _attribute(ordered, changes, pull_requests or {})
    cost: dict[tuple[str, UUID | None], Decimal] = defaultdict(Decimal)
    unpriced: dict[UUID | None, UnpricedUsage] = defaultdict(UnpricedUsage)
    for attempt in attempts:
        settled = attempt.settled_at
        if settled is None:
            continue
        if (since is not None and settled < since) or (until is not None and settled >= until):
            continue
        component, change_id = assigned[attempt.run_id]
        cost[component, change_id] += attempt.cost_usd
        volume = unpriced[change_id]
        volume.calls += attempt.unpriced_cost_events
        volume.estimated_tokens += attempt.unpriced_tokens
    rows = []
    for change in changes:
        used = cost.get(("model_usage", change.change_id))
        rework = cost.get(("rework", change.change_id))
        if since is not None and used is None and rework is None:
            continue  # no attempt of this change settled in the window
        model_usage, rework_usd = used or Decimal(0), rework or Decimal(0)
        volume = unpriced.get(change.change_id, UnpricedUsage())
        waits = reviews.get(change.change_id, ())
        rows.append(
            ChangeCost(
                change_id=change.change_id,
                repo_full_name=change.repo_full_name,
                pr_number=change.pr_number,
                task_id=change.task_id,
                landed_at=change.landed_at,
                total_usd=model_usage + rework_usd,
                model_usage=CostComponent(cost_usd=model_usage),
                rework=CostComponent(cost_usd=rework_usd),
                ci_compute=CostComponent(
                    status="not_measured", cost_usd=None, reason=CI_NOT_MEASURED
                ),
                review=ReviewTime(
                    elapsed_seconds=sum(w.total_seconds() for w in waits),
                    decided_requests=len(waits),
                )
                if waits
                else ReviewTime(status="not_measured", reason=NO_REVIEW),
                unpriced=volume,
                excludes_unpriced=volume.calls > 0,
            )
        )
    return rows, cost.get(("undelivered", None), Decimal(0)), unpriced.get(None, UnpricedUsage())


class SqlChangeCostReader:
    """Workspace-scoped per-change cost over the real tables, on #196's attempts."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory
        self._attempts = SqlFactoryMetricsReader(session_factory)

    def change(self, *, workspace_id: UUID, change_id: UUID) -> ChangeCost | None:
        """One delivered change over its whole history; ``None`` when not in the workspace."""
        now = datetime.now(UTC)
        changes, pull_requests, reviews, _ = self._load(workspace_id)
        if not any(c.change_id == change_id for c in changes):
            return None
        attempts = self._attempts.attempts(workspace_id=workspace_id, since=EPOCH, until=now)
        # Every change takes part: a later change's own attempt is never this one's rework.
        rows, _, _ = itemise(attempts, changes, reviews=reviews, pull_requests=pull_requests)
        return next(row for row in rows if row.change_id == change_id)

    def report(
        self,
        *,
        workspace_id: UUID,
        project_id: UUID | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> ChangeCostReport:
        """Per-change cost of the attempts settled in ``[since, until)``, as #196 selects them.

        With ``project_id``, only changes and attempts on that project's tasks.
        """
        until = _utc(until) if until is not None else datetime.now(UTC)
        since = _utc(since) if since is not None else until - timedelta(days=DEFAULT_WINDOW_DAYS)
        changes, pull_requests, reviews, project_of = self._load(workspace_id)
        # shortcut: reads every attempt before ``until`` so rework can follow an older
        # landing; bound it by the oldest change still reworked if histories grow large.
        attempts = self._attempts.attempts(workspace_id=workspace_id, since=EPOCH, until=until)
        if project_id is not None:
            attempts = [a for a in attempts if project_of.get(a.task_id) == project_id]
            changes = [c for c in changes if project_of.get(c.task_id) == project_id]
        rows, undelivered, volume = itemise(
            attempts,
            changes,
            reviews=reviews,
            pull_requests=pull_requests,
            since=since,
            until=until,
        )
        for row in rows:
            volume = UnpricedUsage(
                calls=volume.calls + row.unpriced.calls,
                estimated_tokens=volume.estimated_tokens + row.unpriced.estimated_tokens,
            )
        return ChangeCostReport(
            project_id=project_id,
            since=since,
            until=until,
            changes=rows,
            undelivered_usd=undelivered,
            total_usd=sum((row.total_usd for row in rows), undelivered),
            unpriced=volume,
            excludes_unpriced=volume.calls > 0,
        )

    def _load(
        self, workspace_id: UUID
    ) -> tuple[
        list[Change],
        dict[UUID, PullRequest],
        dict[UUID, list[timedelta]],
        dict[UUID | None, UUID],
    ]:
        """The workspace's delivered changes, each run's pull request, review waits, projects."""
        from sqlalchemy import or_, select

        from scf_db.models import AgentRun, ApprovalRequest, ChangeOutcome, Task

        with self._session_factory() as session:
            changes: list[Change] = []
            pull_requests: dict[UUID, PullRequest] = {}
            for outcome, task_id, inputs, workflow_run_id in session.execute(
                select(ChangeOutcome, AgentRun.task_id, AgentRun.inputs, AgentRun.workflow_run_id)
                .join(AgentRun, AgentRun.id == ChangeOutcome.agent_run_id)
                .where(ChangeOutcome.workspace_id == workspace_id)
            ):
                pull_requests[outcome.agent_run_id] = (
                    outcome.repo_full_name.casefold(),
                    outcome.pr_number,
                )
                if outcome.outcome != LANDED:
                    continue
                changes.append(
                    Change(
                        change_id=outcome.id,
                        run_id=outcome.agent_run_id,
                        repo_full_name=outcome.repo_full_name,
                        pr_number=outcome.pr_number,
                        landed_at=_utc(outcome.outcome_at),
                        task_id=task_id or _task_of(inputs),
                        workflow_run_id=workflow_run_id,
                    )
                )
            by_run: dict[UUID | None, UUID] = {c.run_id: c.change_id for c in changes}
            by_workflow: dict[UUID | None, UUID] = {
                c.workflow_run_id: c.change_id for c in changes if c.workflow_run_id
            }
            reviews: dict[UUID, list[timedelta]] = defaultdict(list)
            for run_id, workflow_run_id, asked, decided in session.execute(
                select(
                    ApprovalRequest.agent_run_id,
                    ApprovalRequest.workflow_run_id,
                    ApprovalRequest.created_at,
                    ApprovalRequest.decided_at,
                ).where(
                    ApprovalRequest.workspace_id == workspace_id,
                    ApprovalRequest.decided_at.is_not(None),
                    or_(
                        ApprovalRequest.agent_run_id.in_(list(by_run)),
                        ApprovalRequest.workflow_run_id.in_(list(by_workflow)),
                    ),
                )
            ):
                change_id = by_run.get(run_id) or by_workflow.get(workflow_run_id)
                if change_id is not None and decided is not None:
                    reviews[change_id].append(_utc(decided) - _utc(asked))
            project_of: dict[UUID | None, UUID] = dict(
                session.execute(
                    select(Task.id, Task.project_id).where(Task.workspace_id == workspace_id)
                ).all()
            )
        return changes, pull_requests, reviews, project_of
