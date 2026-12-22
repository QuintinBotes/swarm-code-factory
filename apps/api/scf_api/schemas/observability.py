"""Request bodies: the run-trace producer route (slice RT-7) and spend budgets (#626)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from scf_contracts import Step
from scf_contracts.enums import RunStatus
from scf_db.models.enums import BudgetBreach, BudgetPeriod, BudgetScope


class RecordRunRequest(BaseModel):
    """Body for ``POST /observability/runs/{run_id}/trace`` — record/update a run trace.

    The producer (agent/workflow runtime) posts a run's step trace as it
    progresses; ``status`` drives which ``run.*`` realtime event fans out to the
    workspace's live ``/ws`` sockets (started/updated/completed/failed).
    """

    steps: list[Step] = Field(default_factory=list)
    status: RunStatus | None = None
    confidence: float | None = None


class BudgetIn(BaseModel):
    """Body for ``POST`` and ``PUT /observability/analytics/budgets``.

    ``automatic_only`` counts, and stops, only the runs no person started.
    ``on_breach`` is what becomes of those: ``pause`` starts none until the next
    period, ``ask`` leaves them for a person to start. ``hard_cap`` stops every run.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=255)
    scope: BudgetScope = BudgetScope.WORKSPACE
    #: Of a ``project`` budget.
    project_id: uuid.UUID | None = None
    #: The ``owner/name`` of a ``repository`` budget.
    repository: str | None = Field(default=None, min_length=1, max_length=512)
    period: BudgetPeriod = BudgetPeriod.MONTHLY
    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    currency: str = Field(default="USD", pattern="^[A-Z]{3}$")
    hard_cap: bool = False
    automatic_only: bool = False
    on_breach: BudgetBreach = BudgetBreach.PAUSE

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.project_id is not None) != (self.scope is BudgetScope.PROJECT):
            raise ValueError("a project budget, and no other, names its project_id")
        if (self.repository is not None) != (self.scope is BudgetScope.REPOSITORY):
            raise ValueError("a repository budget, and no other, names its repository")
        if self.hard_cap and self.automatic_only:
            raise ValueError("a hard cap stops every run, so it cannot be automatic_only")
        return self


__all__ = ["BudgetIn", "RecordRunRequest"]
