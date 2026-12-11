"""F40-OBS-ANALYTICS service: workspace-isolated reads over the deep-analytics
backends in ``scf_obs.analytics``.

Mirrors ``CostService``'s isolation discipline (reusing its ``ScopeResolver``
Protocol/``SqlScopeResolver`` directly rather than re-deriving it): every read
is scoped by the authenticated principal's ``workspace_id``; a
``project_id``/``budget_id`` belonging to another workspace (or nothing)
surfaces as :class:`ScopeNotFoundError` -> HTTP 404 (no existence leak).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

from scf_api.services.cost_service import ScopeResolver, SqlScopeResolver
from scf_obs.analytics.budgets import (
    Budget,
    BudgetHold,
    BudgetStatus,
    CapRefusal,
    RunSpend,
    SqlBudgetReader,
    SqlRunSpendReader,
    evaluate_budget,
    hard_cap_reason,
    next_period,
    period_start,
    projected_spend,
)
from scf_obs.analytics.coverage import (
    CoverageSnapshotDTO,
    CoverageTrendPoint,
    SqlCoverageRepository,
)
from scf_obs.analytics.dora import DoraMetrics, SqlDoraReader
from scf_obs.analytics.fx import DbFxRateBook, FxRateBook
from scf_obs.analytics.incidents import IncidentReliabilityMetrics, SqlIncidentReliabilityReader
from scf_obs.cost.repository import CostReader, SqlCostReader

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

__all__ = ["ObservabilityAnalyticsService", "ScopeNotFoundError", "build_analytics_service"]

#: How far back the runs go that say what one more run is expected to cost (#626).
_EXPECTED_COST_DAYS = 30


class ScopeNotFoundError(LookupError):
    """Unknown scope id OR a cross-workspace scope id (both -> 404)."""


class ObservabilityAnalyticsService:
    """Workspace-isolated reads over incident reliability, DORA, budgets, coverage."""

    def __init__(
        self,
        *,
        incidents: SqlIncidentReliabilityReader,
        dora: SqlDoraReader,
        budgets: SqlBudgetReader,
        coverage: SqlCoverageRepository,
        cost_reader: CostReader,
        fx: FxRateBook,
        scopes: ScopeResolver,
        run_spend: SqlRunSpendReader | None = None,
    ) -> None:
        self._incidents = incidents
        self._dora = dora
        self._budgets = budgets
        self._coverage = coverage
        self._cost_reader = cost_reader
        self._fx = fx
        self._scopes = scopes
        self._run_spend = run_spend

    def _check_project(self, workspace_id: UUID, project_id: UUID | None) -> None:
        if project_id is None:
            return
        owner = self._scopes.workspace_of("project", project_id)
        if owner is None or owner != workspace_id:
            raise ScopeNotFoundError(project_id)

    def incident_reliability(
        self,
        *,
        workspace_id: UUID,
        project_id: UUID | None,
        frm: datetime | None,
        to: datetime | None,
    ) -> IncidentReliabilityMetrics:
        self._check_project(workspace_id, project_id)
        return self._incidents.reliability(
            workspace_id=workspace_id, project_id=project_id, frm=frm, to=to
        )

    def dora_metrics(
        self,
        *,
        workspace_id: UUID,
        project_id: UUID | None,
        frm: datetime | None,
        to: datetime | None,
    ) -> DoraMetrics:
        self._check_project(workspace_id, project_id)
        return self._dora.dora_metrics(
            workspace_id=workspace_id, project_id=project_id, frm=frm, to=to
        )

    def budget_status(self, *, workspace_id: UUID, budget_id: UUID) -> BudgetStatus:
        budget = self._budgets.get(workspace_id=workspace_id, budget_id=budget_id)
        if budget is None:
            raise ScopeNotFoundError(budget_id)
        return self._evaluate(budget)

    def list_budget_statuses(self, *, workspace_id: UUID) -> list[BudgetStatus]:
        return [self._evaluate(b) for b in self._budgets.list(workspace_id=workspace_id)]

    def over_cap(self, *, workspace_id: UUID) -> list[tuple[Budget, str]]:
        """Each budget that is spent, projected over or not comparable, and why."""
        found = []
        for budget in self._budgets.list(workspace_id=workspace_id):
            status = self._evaluate(budget)
            reason = hard_cap_reason(budget, status)
            if reason is None and status.fx_unavailable:
                reason = f"spend_unknown: no exchange rate for {budget.currency}"
            elif reason is None and status.over_budget:
                reason = (
                    f"over_budget: spent {status.spend_in_budget_currency:.2f} of "
                    f"{budget.amount:.2f} {budget.currency} this {budget.period} period"
                )
            if reason is None and budget.automatic_only and budget.scope != "change":
                # Not spent, yet no more runs start by themselves under it.
                held = self._automatic_hold(budget)
                reason = held.reason if held is not None else None
            if reason is not None:
                found.append((budget, reason))
        return found

    def _evaluate(self, budget: Budget) -> BudgetStatus:
        return self._evaluate_with_spend(budget)[0]

    def _runs(self, budget: Budget, since: datetime) -> list[RunSpend]:
        assert self._run_spend is not None, "build_analytics_service sets it"
        return self._run_spend.runs(
            workspace_id=budget.workspace_id,
            since=since,
            project_id=budget.project_id,
            repository=budget.repository,
            automatic_only=budget.automatic_only,
        )

    def _spend(
        self, budget: Budget, *, now: datetime, task_id: UUID | None = None
    ) -> tuple[Decimal, bool]:
        """The budget's spend this period, and whether it was used and all of it unpriced.

        A ``change`` budget's is the task's, or the costliest one's without a task.
        """
        since = period_start(budget.period, now)
        if budget.scope == "change":
            spent: dict[UUID, Decimal] = {}
            for run in self._runs(budget, since):
                if run.task_id is not None and task_id in (None, run.task_id):
                    spent[run.task_id] = spent.get(run.task_id, Decimal(0)) + run.cost_usd
            most = max(spent.values(), default=Decimal(0))
            return most, bool(spent) and most == 0
        if budget.scope == "repository" or budget.automatic_only:
            runs = self._runs(budget, since)
            total = sum((run.cost_usd for run in runs), Decimal(0))
            return total, bool(runs) and total == 0
        scope, scope_id = (
            ("project", budget.project_id)
            if budget.project_id
            else ("workspace", budget.workspace_id)
        )
        spend = self._cost_reader.summary(
            workspace_id=budget.workspace_id,
            scope=scope,
            scope_id=scope_id,
            group_by="none",
            frm=since,
            to=now,
        )
        # shortcut: zero-cost ledger rows stand for unpriced usage; the summary
        # carries no price ids. Read ``price_id`` if priced zero-cost calls appear.
        unpriced_only = spend.total_cost_usd == 0 and any(
            bucket.request_count for bucket in spend.buckets
        )
        return Decimal(spend.total_cost_usd), unpriced_only

    def _evaluate_with_spend(
        self, budget: Budget, *, task_id: UUID | None = None
    ) -> tuple[BudgetStatus, bool]:
        now = datetime.now(UTC)
        spent, unpriced_only = self._spend(budget, now=now, task_id=task_id)
        return evaluate_budget(budget, spent, fx=self._fx, at=now), unpriced_only

    def automatic_start_hold(
        self,
        *,
        workspace_id: UUID,
        project_id: UUID | None = None,
        repository: str | None = None,
        task_id: UUID | None = None,
    ) -> BudgetHold | None:
        """Why no run may start here without a person, or ``None`` when one may (#626).

        Every automatic starter asks this first. A run is held when the spend projected
        for the period, with that run, is over a budget that covers it; the next period
        starts from nothing. A budget that cannot be read or compared holds it too
        (ADR-0007). A run a person starts is not asked about: only hard caps stop it.
        """
        try:
            budgets = self._budgets.list(workspace_id=workspace_id)
        except Exception:
            return BudgetHold(
                action="ask", reason="budget_unavailable: the budget store could not be read"
            )
        holds = []
        for budget in budgets:
            if not budget.covers(project_id=project_id, repository=repository, task_id=task_id):
                continue
            try:
                hold = self._automatic_hold(budget, task_id=task_id)
            except Exception:
                reason = (
                    f"budget_unavailable: budget {budget.name!r} ({budget.id}) could not "
                    "be evaluated: the cost ledger could not be read"
                )
                hold = BudgetHold(action="ask", reason=reason, budget=budget)
            if hold is not None:
                holds.append(hold)
        # A person asked about one budget decides for the paused ones too.
        return min(holds, key=lambda hold: hold.action, default=None)

    def _automatic_hold(self, budget: Budget, *, task_id: UUID | None = None) -> BudgetHold | None:
        now = datetime.now(UTC)
        spent, _ = self._spend(budget, now=now, task_id=task_id)
        runs = [
            run
            for run in self._runs(budget, period_start(budget.period, now))
            if budget.scope != "change" or run.task_id == task_id
        ]
        recent = self._runs(budget, now - timedelta(days=_EXPECTED_COST_DAYS))
        status = evaluate_budget(budget, spent, fx=self._fx, at=now)
        projected = evaluate_budget(
            budget, projected_spend(spent, runs, recent), fx=self._fx, at=now
        )
        cap = f"budget {budget.name!r} ({budget.id})"
        if status.spend_in_budget_currency is None or projected.spend_in_budget_currency is None:
            reason = f"budget_unavailable: {cap} has no exchange rate for {budget.currency}"
            return BudgetHold(action="ask", reason=reason, budget=budget)
        if not projected.over_budget and status.spend_in_budget_currency < budget.amount:
            return None
        return BudgetHold(
            action=budget.on_breach,
            reason=(
                f"budget_{budget.on_breach}: {cap} is projected to spend "
                f"{projected.spend_in_budget_currency:.2f} of {budget.amount:.2f} "
                f"{budget.currency} this {budget.period} period"
            ),
            budget=budget,
            resumes_at=next_period(budget.period, now),
        )

    def hard_cap_refusal(
        self,
        *,
        workspace_id: UUID,
        project_id: UUID | None,
        repository: str | None = None,
        task_id: UUID | None = None,
        refuse_unreadable_store: bool = True,
    ) -> CapRefusal | None:
        """The first spent hard cap covering a run on this project, repository and task (#230).

        Fails closed (ADR-0007): a ledger that cannot be read under a hard cap refuses,
        and so, by default, does a budget store that cannot be read. A run already
        admitted passes ``refuse_unreadable_store=False``: admission checked its caps,
        and a store it cannot read now shows no hard cap to enforce.
        A workspace with no hard cap never reads the ledger, so it is unaffected.
        """
        try:
            caps = [
                budget
                for budget in self._budgets.list(workspace_id=workspace_id)
                if budget.hard_cap
                # It stops no run in flight, and none a person starts (#626).
                and not budget.automatic_only
                and budget.covers(project_id=project_id, repository=repository, task_id=task_id)
            ]
        except Exception:
            if not refuse_unreadable_store:
                return None
            return CapRefusal(reason="spend_cap_unavailable: the budget store could not be read")
        for budget in caps:
            try:
                status, unpriced_only = self._evaluate_with_spend(budget, task_id=task_id)
            except Exception:
                return CapRefusal(
                    reason=f"spend_cap_unavailable: budget {budget.name!r} ({budget.id}) "
                    "could not be evaluated: the cost ledger could not be read",
                    budget=budget,
                )
            reason = hard_cap_reason(budget, status, unpriced_only=unpriced_only)
            if reason is not None:
                return CapRefusal(reason=reason, budget=budget, status=status)
        return None

    def coverage_trend(
        self,
        *,
        workspace_id: UUID,
        project_id: UUID,
        repo_id: str | None,
        frm: date | None,
        to: date | None,
    ) -> list[CoverageSnapshotDTO]:
        self._check_project(workspace_id, project_id)
        return self._coverage.trend(project_id=project_id, repo_id=repo_id, frm=frm, to=to)

    def coverage_rollup(
        self, *, workspace_id: UUID, frm: date | None, to: date | None
    ) -> list[CoverageTrendPoint]:
        return self._coverage.org_rollup(workspace_id=workspace_id, frm=frm, to=to)


def build_analytics_service(factory: sessionmaker[Session]) -> ObservabilityAnalyticsService:
    """The DB-backed analytics service over ``factory``."""
    return ObservabilityAnalyticsService(
        incidents=SqlIncidentReliabilityReader(factory),
        dora=SqlDoraReader(factory),
        budgets=SqlBudgetReader(factory),
        coverage=SqlCoverageRepository(factory),
        cost_reader=SqlCostReader(factory),
        fx=DbFxRateBook(factory),
        scopes=SqlScopeResolver(factory),
        run_spend=SqlRunSpendReader(factory),
    )
