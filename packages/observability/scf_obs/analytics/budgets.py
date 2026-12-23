"""Budget evaluation: spend-vs-cap comparison with hard-cap alerts.

A :class:`Budget` config (workspace/project scope, period, amount, currency,
``hard_cap``) is evaluated against the ``cost_event`` ledger's USD spend for the
same scope, converted to the budget's currency via :mod:`scf_obs.analytics.fx`.
``hard_cap=True`` budgets that are exceeded raise the ``alert`` flag (the caller
wires this to whatever hard-stop / notification path a deployment chooses — the
evaluator itself is pure and stateless).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

from pydantic import BaseModel

from scf_obs.analytics.fx import FxRateBook, convert

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from scf_db.models.obs_analytics import Budget as BudgetRow

__all__ = [
    "Budget",
    "BudgetHold",
    "BudgetStatus",
    "CapRefusal",
    "RunSpend",
    "SqlBudgetReader",
    "SqlRunSpendReader",
    "budget_dto",
    "evaluate_budget",
    "hard_cap_reason",
    "next_period",
    "period_start",
    "projected_spend",
]


class Budget(BaseModel):
    """A recurring spend cap (mirrors the ``budget`` table)."""

    id: UUID | None = None
    workspace_id: UUID
    name: str
    scope: str = "workspace"  # workspace | project | repository | change
    project_id: UUID | None = None
    #: The ``owner/name`` a ``repository`` budget covers.
    repository: str | None = None
    period: str = "monthly"  # daily | weekly | monthly
    amount: Decimal
    currency: str = "USD"
    hard_cap: bool = True
    #: Counts and stops only the runs no person started (#626).
    automatic_only: bool = False
    on_breach: str = "pause"  # pause | ask

    def covers(
        self, *, project_id: UUID | None, repository: str | None, task_id: UUID | None
    ) -> bool:
        """Whether a run on this project, repository and task spends under the budget."""
        if self.scope == "repository":
            return (repository or "").casefold() == (self.repository or "").casefold()
        if self.scope == "change":
            return task_id is not None
        return self.project_id in (None, project_id)


def period_start(period: str, at: datetime) -> datetime:
    """When ``period``'s current one began: midnight, Monday or the 1st, in UTC."""
    day = at.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "daily":
        return day
    return day - timedelta(days=day.weekday()) if period == "weekly" else day.replace(day=1)


def next_period(period: str, at: datetime) -> datetime:
    """When the period after ``at``'s begins."""
    # One day, week or month and a bit on from its start is always inside the next one.
    onward = {"daily": 1, "weekly": 7}.get(period, 31)
    return period_start(period, period_start(period, at) + timedelta(days=onward))


class BudgetStatus(BaseModel):
    """The evaluated state of a budget against a period's actual spend."""

    budget_id: UUID | None = None
    budget: Budget | None = None
    spend_usd: Decimal
    spend_in_budget_currency: Decimal | None = None
    amount: Decimal
    currency: str
    pct_used: float | None = None
    over_budget: bool = False
    hard_cap: bool = True
    alert: bool = False
    fx_unavailable: bool = False
    #: Calls without a price: the spend leaves them out (#1074).
    unpriced_calls: int = 0


def evaluate_budget(
    budget: Budget,
    spend_usd: Decimal,
    *,
    fx: FxRateBook,
    at: datetime,
    unpriced_calls: int = 0,
) -> BudgetStatus:
    """Compare ``spend_usd`` against ``budget``, converting currency via ``fx``.

    When no FX rate is available for a non-USD budget, ``spend_in_budget_currency``
    and ``pct_used`` are left ``None`` and ``fx_unavailable=True`` — the caller
    never silently compares mismatched currencies, and (per the "hard-cap alerts
    can never be silently skipped" principle) a hard-cap budget with unresolved
    FX still raises ``alert`` so an operator is not left blind by a pricing gap. So
    does one whose spend leaves out ``unpriced_calls``: it cannot bound those.
    """
    converted = convert(spend_usd, base="USD", quote=budget.currency, at=at, book=fx)
    if converted is None:
        return BudgetStatus(
            budget_id=budget.id,
            budget=budget,
            spend_usd=spend_usd,
            amount=budget.amount,
            currency=budget.currency,
            hard_cap=budget.hard_cap,
            alert=budget.hard_cap,
            fx_unavailable=True,
            unpriced_calls=unpriced_calls,
        )

    pct_used = float(converted / budget.amount) if budget.amount else None
    over_budget = budget.amount > 0 and converted > budget.amount
    return BudgetStatus(
        budget_id=budget.id,
        budget=budget,
        spend_usd=spend_usd,
        spend_in_budget_currency=converted,
        amount=budget.amount,
        currency=budget.currency,
        pct_used=pct_used,
        over_budget=over_budget,
        hard_cap=budget.hard_cap,
        alert=budget.hard_cap and (over_budget or unpriced_calls > 0),
        unpriced_calls=unpriced_calls,
    )


class CapRefusal(BaseModel):
    """Why a hard cap stops spending under it (#230): the cap, its spend and its limit."""

    reason: str
    budget: Budget | None = None
    status: BudgetStatus | None = None


def hard_cap_reason(budget: Budget, status: BudgetStatus) -> str | None:
    """Why ``budget`` refuses spending now, or ``None`` while it has headroom.

    Only a hard cap refuses. A cap is spent once spend reaches its amount; a cap
    with no exchange rate for its currency cannot be evaluated, which refuses too
    (ADR-0007). A call without a price is no reason to refuse, or a hard cap would stop
    every local CLI: the token budget bounds it, and the status says it is not counted.
    """
    if not budget.hard_cap:
        return None
    cap = f"budget {budget.name!r} ({budget.id})"
    unpriced = status.unpriced_calls
    note = f"; not counted: {unpriced} call(s) without a price" if unpriced else ""
    if status.fx_unavailable or status.spend_in_budget_currency is None:
        return f"spend_cap_unavailable: {cap} has no exchange rate for {budget.currency}{note}"
    if status.spend_in_budget_currency >= budget.amount:
        return (
            f"spend_cap_reached: {cap} spent {status.spend_in_budget_currency:.2f} of "
            f"{budget.amount:.2f} {budget.currency} this {budget.period} period{note}"
        )
    return None


class BudgetHold(BaseModel):
    """Why a budget keeps a run from starting by itself (#626)."""

    #: ``pause``: until the next period. ``ask``: a person is asked to start it.
    action: str
    reason: str
    budget: Budget | None = None
    resumes_at: datetime | None = None


@dataclass(frozen=True)
class RunSpend:
    """What one run (its workflow run, when it has one) spent."""

    run_id: UUID
    task_id: UUID | None
    cost_usd: Decimal
    active: bool
    unpriced_calls: int = 0


def projected_spend(
    spent: Decimal, runs: Sequence[RunSpend], recent: Sequence[RunSpend]
) -> Decimal:
    """The period's spend once one more run and those still going have finished.

    Each is expected to cost the mean of the ``recent`` finished runs, so with none to
    go by only the spend so far counts.
    """
    finished = [r.cost_usd for r in recent if not r.active and r.cost_usd > 0]
    expected = sum(finished, Decimal(0)) / len(finished) if finished else Decimal(0)
    going = sum((max(expected - r.cost_usd, Decimal(0)) for r in runs if r.active), Decimal(0))
    return spent + going + expected


class SqlRunSpendReader:
    """What each run of a workspace spent since a time, from the cost ledger."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def runs(
        self,
        *,
        workspace_id: UUID,
        since: datetime,
        project_id: UUID | None = None,
        repository: str | None = None,
        automatic_only: bool = False,
    ) -> list[RunSpend]:
        """The runs that spent since ``since``, or began since then and are still going."""
        from sqlalchemy import and_, func, or_, select

        from scf_db.models import AgentRun, CostEvent, RunStatus, Task, WorkflowRun

        going = [RunStatus.PENDING, RunStatus.RUNNING]
        stmt = (
            select(
                func.coalesce(AgentRun.workflow_run_id, AgentRun.id),
                AgentRun.task_id,
                func.coalesce(WorkflowRun.status, AgentRun.status),
                func.sum(CostEvent.cost_usd),
                func.count(CostEvent.id) - func.count(CostEvent.price_id),
            )
            .select_from(AgentRun)
            .outerjoin(
                CostEvent,
                and_(CostEvent.agent_run_id == AgentRun.id, CostEvent.occurred_at >= since),
            )
            .outerjoin(WorkflowRun, WorkflowRun.id == AgentRun.workflow_run_id)
            .where(
                AgentRun.workspace_id == workspace_id,
                or_(
                    CostEvent.id.is_not(None),
                    and_(AgentRun.status.in_(going), AgentRun.created_at >= since),
                ),
            )
            .group_by(
                func.coalesce(AgentRun.workflow_run_id, AgentRun.id),
                AgentRun.task_id,
                func.coalesce(WorkflowRun.status, AgentRun.status),
            )
        )
        if project_id is not None:
            stmt = stmt.join(Task, Task.id == AgentRun.task_id).where(Task.project_id == project_id)
        if repository is not None:
            named = AgentRun.inputs[("context", "repo_full_name")].as_string()
            stmt = stmt.where(func.lower(named) == repository.lower())
        if automatic_only:
            stmt = stmt.where(
                or_(
                    WorkflowRun.context[("trigger", "automatic")].as_boolean().is_(True),
                    AgentRun.inputs[("context", "automatic")].as_boolean().is_(True),
                )
            )
        done = {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.ESCALATED}
        out: dict[UUID, RunSpend] = {}
        with self._session_factory() as session:
            for run_id, task_id, status, cost, unpriced in session.execute(stmt):
                cost, active = Decimal(str(cost or 0)), RunStatus(status) not in done
                seen = out.get(run_id)
                if seen is not None:
                    cost, active = cost + seen.cost_usd, active or seen.active
                    unpriced += seen.unpriced_calls
                out[run_id] = RunSpend(run_id, task_id, cost, active, unpriced)
        return list(out.values())


def budget_dto(row: BudgetRow) -> Budget:
    """The stored ``row`` as a :class:`Budget`."""
    return Budget(
        id=row.id,
        workspace_id=row.workspace_id,
        name=row.name,
        scope=row.scope.value if hasattr(row.scope, "value") else row.scope,
        project_id=row.project_id,
        period=row.period.value if hasattr(row.period, "value") else row.period,
        amount=Decimal(row.amount),
        currency=row.currency,
        hard_cap=row.hard_cap,
        repository=row.repository,
        automatic_only=row.automatic_only,
        on_breach=str(row.on_breach),
    )


class SqlBudgetReader:
    """List/get ``budget`` rows for a workspace."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def get(self, *, workspace_id: UUID, budget_id: UUID) -> Budget | None:
        from sqlalchemy import select

        from scf_db.models.obs_analytics import Budget as BudgetRow

        with self._session_factory() as session:
            stmt = select(BudgetRow).where(
                BudgetRow.id == budget_id, BudgetRow.workspace_id == workspace_id
            )
            row = session.scalars(stmt).first()
            return None if row is None else budget_dto(row)

    def list(self, *, workspace_id: UUID) -> list[Budget]:
        from sqlalchemy import select

        from scf_db.models.obs_analytics import Budget as BudgetRow

        with self._session_factory() as session:
            stmt = select(BudgetRow).where(BudgetRow.workspace_id == workspace_id)
            return [budget_dto(row) for row in session.scalars(stmt)]
