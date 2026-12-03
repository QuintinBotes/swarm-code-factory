"""Cost API router (F38) — the in-product cost surface over the ledger.

Reads (``viewer``+, ``Permission.READ``): per-task cost, scoped summaries, and
timeseries. Mutations (``admin``): price-book writes and reprice, both audited.
Every endpoint is workspace-isolated: a cross-workspace ``scope_id`` returns
**404** (no existence leak, spec AC14). ``/metrics`` (Prometheus exposition) is
infra-internal and NOT part of this authenticated product surface — see
``/observability/metrics``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status

from scf_api.auth.rbac import Permission
from scf_api.db import get_session_factory
from scf_api.deps import Principal, get_current_principal
from scf_api.routers._rbac import require_permission
from scf_api.schemas.cost import (
    ChangeCost,
    ChangeCostReport,
    CostSummary,
    CostTimeseries,
    ModelPrice,
    ModelPriceListResponse,
    PriceCreateRequest,
    RepriceRequest,
    RepriceResponse,
)
from scf_api.services.cost_service import (
    CostService,
    ScopeNotFoundError,
    SessionAuditSink,
    SqlPriceStore,
    SqlScopeResolver,
)
from scf_obs.cost.per_change import SqlChangeCostReader
from scf_obs.cost.pricing import DbPriceBook
from scf_obs.cost.repository import SqlCostLedger, SqlCostReader

router = APIRouter(tags=["cost"], dependencies=[Depends(get_current_principal)])

ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]
AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]


def get_cost_service() -> CostService:
    """Build the DB-backed cost service (overridable in tests via DI)."""
    factory = get_session_factory()
    return CostService(
        reader=SqlCostReader(factory),
        ledger=SqlCostLedger(factory),
        price_book=DbPriceBook(factory),
        prices=SqlPriceStore(factory),
        scopes=SqlScopeResolver(factory),
        audit=SessionAuditSink(factory),
    )


ServiceDep = Annotated[CostService, Depends(get_cost_service)]


def get_change_cost_reader() -> SqlChangeCostReader:
    """The per-change cost reader (#229), overridable in tests via DI."""
    return SqlChangeCostReader(get_session_factory())


def get_scope_resolver() -> SqlScopeResolver:
    return SqlScopeResolver(get_session_factory())


ChangeReaderDep = Annotated[SqlChangeCostReader, Depends(get_change_cost_reader)]
ScopesDep = Annotated[SqlScopeResolver, Depends(get_scope_resolver)]


def _guard[T](call: Callable[[], T]) -> T:
    """Translate service errors into the API's HTTP contract."""
    try:
        return call()
    except ScopeNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="scope not found"
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


@router.get(
    "/tasks/{task_id}/cost",
    response_model=CostSummary,
    summary="Per-task spend (grouped by workflow phase).",
)
def task_cost(task_id: uuid.UUID, principal: ReaderDep, service: ServiceDep) -> CostSummary:
    return _guard(lambda: service.task_cost(workspace_id=principal.workspace_id, task_id=task_id))


@router.get(
    "/cost/summary",
    response_model=CostSummary,
    summary="Aggregate spend for a scope with a grouped breakdown.",
)
def cost_summary(
    principal: ReaderDep,
    service: ServiceDep,
    scope: Annotated[str, Query(pattern="^(workspace|project|task)$")] = "workspace",
    scope_id: Annotated[uuid.UUID | None, Query()] = None,
    group_by: Annotated[
        str, Query(pattern="^(phase|provider|model|tier|strategy|none)$")
    ] = "provider",
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: Annotated[datetime | None, Query()] = None,
) -> CostSummary:
    resolved_scope_id = scope_id if scope_id is not None else principal.workspace_id
    return _guard(
        lambda: service.summary(
            workspace_id=principal.workspace_id,
            scope=scope,
            scope_id=resolved_scope_id,
            group_by=group_by,
            frm=from_,
            to=to,
        )
    )


@router.get(
    "/cost/timeseries",
    response_model=CostTimeseries,
    summary="Bucketed spend over time, one series per group key.",
)
def cost_timeseries(
    principal: ReaderDep,
    service: ServiceDep,
    scope: Annotated[str, Query(pattern="^(workspace|project|task)$")] = "workspace",
    scope_id: Annotated[uuid.UUID | None, Query()] = None,
    bucket: Annotated[str, Query(pattern="^(hour|day|week)$")] = "day",
    group_by: Annotated[
        str, Query(pattern="^(phase|provider|model|tier|strategy|none)$")
    ] = "provider",
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: Annotated[datetime | None, Query()] = None,
) -> CostTimeseries:
    resolved_scope_id = scope_id if scope_id is not None else principal.workspace_id
    return _guard(
        lambda: service.timeseries(
            workspace_id=principal.workspace_id,
            scope=scope,
            scope_id=resolved_scope_id,
            bucket=bucket,
            group_by=group_by,
            frm=from_,
            to=to,
        )
    )


@router.get(
    "/cost/changes",
    response_model=ChangeCostReport,
    summary="Itemised cost of each delivered change in a workspace or project (#229).",
)
def change_costs(
    principal: ReaderDep,
    reader: ChangeReaderDep,
    scopes: ScopesDep,
    project_id: Annotated[uuid.UUID | None, Query()] = None,
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: Annotated[datetime | None, Query()] = None,
) -> ChangeCostReport:
    """Per-change cost over the attempts settled in the window (default: the last 30 days).

    The changes' totals plus ``undelivered_usd`` equal the numerator of the factory
    metrics' cost per merged change for the same window. Rework is attributed by the
    same task or the same pull request; a follow-up fix filed under a new task is not
    counted as rework of the change it fixes. A project of another workspace is 404.
    """
    if project_id is not None and scopes.workspace_of("project", project_id) != (
        principal.workspace_id
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="scope not found")
    return reader.report(
        workspace_id=principal.workspace_id, project_id=project_id, since=from_, until=to
    )


@router.get(
    "/cost/changes/{change_id}",
    response_model=ChangeCost,
    summary="The itemised cost of one delivered change (#229).",
)
def change_cost(change_id: uuid.UUID, principal: ReaderDep, reader: ChangeReaderDep) -> ChangeCost:
    """Model usage, rework, review time and CI compute for one landed change.

    ``change_id`` is the change's ``change_outcome`` id. A component SCF cannot measure
    is ``not_measured`` and left out of the total; CI compute always is, for SCF holds
    no billable CI duration. Unpriced usage is reported apart and never as zero cost.
    Rework is attributed by the same task or pull request only (see ``/cost/changes``).
    Another workspace's change is 404.
    """
    found = reader.change(workspace_id=principal.workspace_id, change_id=change_id)
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="change not found")
    return found


@router.get(
    "/cost/prices",
    response_model=ModelPriceListResponse,
    summary="List the price book visible to this workspace (globals + overrides).",
)
def list_prices(
    principal: ReaderDep,
    service: ServiceDep,
    provider: str | None = Query(default=None),
    model: str | None = Query(default=None),
) -> ModelPriceListResponse:
    items = service.list_prices(workspace_id=principal.workspace_id, provider=provider, model=model)
    return ModelPriceListResponse(items=items)


@router.post(
    "/cost/prices",
    response_model=ModelPrice,
    status_code=status.HTTP_201_CREATED,
    summary="Add a workspace price override (admin; audited as cost.price_set).",
)
def set_price(body: PriceCreateRequest, principal: AdminDep, service: ServiceDep) -> ModelPrice:
    return _guard(
        lambda: service.set_price(
            workspace_id=principal.workspace_id,
            actor_id=principal.user_id,
            data=body,
        )
    )


@router.post(
    "/cost/reprice",
    response_model=RepriceResponse,
    summary="Re-price historical cost events (admin; audited as cost.repriced).",
)
def reprice(body: RepriceRequest, principal: AdminDep, service: ServiceDep) -> RepriceResponse:
    updated = _guard(
        lambda: service.reprice(
            workspace_id=principal.workspace_id,
            actor_id=principal.user_id,
            since=body.since,
            provider=body.provider,
            model=body.model,
        )
    )
    return RepriceResponse(updated=updated, workspace_id=principal.workspace_id)
