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
    BudgetStatus,
    CapRefusal,
    SqlBudgetReader,
    evaluate_budget,
    hard_cap_reason,
)
from scf_obs.analytics.coverage import (
    CoverageSnapshotDTO,
    CoverageTrendPoint,
    SqlCoverageRepository,
)
from scf_obs.analytics.dora import DoraMetrics, SqlDoraReader
from scf_obs.analytics.fx import DbFxRateBook, FxRateBook
from scf_obs.analytics.incidents import IncidentReliabilityMetrics, SqlIncidentReliabilityReader
from scf_obs.cost.models import CostSummary
from scf_obs.cost.repository import CostReader, SqlCostReader

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

__all__ = ["ObservabilityAnalyticsService", "ScopeNotFoundError", "build_analytics_service"]

#: Approximate lookback window per budget period (a calendar-exact rolling
#: period is a product decision left to a later slice; documented here rather
#: than silently assumed).
_PERIOD_DAYS: dict[str, int] = {"daily": 1, "weekly": 7, "monthly": 30}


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
    ) -> None:
        self._incidents = incidents
        self._dora = dora
        self._budgets = budgets
        self._coverage = coverage
        self._cost_reader = cost_reader
        self._fx = fx
        self._scopes = scopes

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
        """Each budget whose amount is spent, or cannot be compared with the spend, and why."""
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
            if reason is not None:
                found.append((budget, reason))
        return found

    def _evaluate(self, budget: Budget) -> BudgetStatus:
        return self._evaluate_with_spend(budget)[0]

    def _evaluate_with_spend(self, budget: Budget) -> tuple[BudgetStatus, CostSummary]:
        now = datetime.now(UTC)
        window_days = _PERIOD_DAYS.get(budget.period, 30)
        since = now - timedelta(days=window_days)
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
        status = evaluate_budget(budget, Decimal(spend.total_cost_usd), fx=self._fx, at=now)
        return status, spend

    def hard_cap_refusal(
        self,
        *,
        workspace_id: UUID,
        project_id: UUID | None,
        refuse_unreadable_store: bool = True,
    ) -> CapRefusal | None:
        """The first hard cap covering a run in this workspace/project that is spent (#230).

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
                if budget.hard_cap and budget.project_id in (None, project_id)
            ]
        except Exception:
            if not refuse_unreadable_store:
                return None
            return CapRefusal(reason="spend_cap_unavailable: the budget store could not be read")
        for budget in caps:
            try:
                status, spend = self._evaluate_with_spend(budget)
            except Exception:
                return CapRefusal(
                    reason=f"spend_cap_unavailable: budget {budget.name!r} ({budget.id}) "
                    "could not be evaluated: the cost ledger could not be read",
                    budget=budget,
                )
            # shortcut: zero-cost ledger rows stand for unpriced usage; the summary
            # carries no price ids. Read ``price_id`` if priced zero-cost calls appear.
            unpriced_only = spend.total_cost_usd == 0 and any(
                bucket.request_count for bucket in spend.buckets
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
    )
