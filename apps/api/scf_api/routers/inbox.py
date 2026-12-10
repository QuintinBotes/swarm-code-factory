"""The inbox router (#389): everything in the workspace waiting on the caller.

* ``GET /inbox``                       — open items, the blocking first, then the oldest
  (``include=dismissed`` adds the ones the caller marked done or dismissed), paged by
  ``limit`` and ``cursor``
* ``GET /inbox/count``                 — the caller's open count, for the navigation badge
* ``PUT /inbox/items/{item_id}/state`` — mark an item ``done`` or ``dismissed`` for
  the caller, or ``open`` to take the mark back
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal, get_current_principal
from scf_api.routers._rbac import require_permission
from scf_api.routers.approvals import DeciderDep, ServiceDep
from scf_api.routers.incidents import ServiceDep as IncidentServiceDep
from scf_api.routers.observability import AnalyticsDep
from scf_api.routers.spec import EngineDep
from scf_api.schemas.inbox import InboxCount, InboxItem, InboxItemStateIn, InboxPage
from scf_api.services.inbox import inbox_items, set_item_state, sort_key
from scf_api.services.inbox_sources import source_items
from scf_approval.models import GateStatus

router = APIRouter(prefix="/inbox", tags=["inbox"], dependencies=[Depends(get_current_principal)])

ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]


def get_source_items(
    session: DbSession,
    principal: ReaderDep,
    specs: EngineDep,
    incidents: IncidentServiceDep,
    analytics: AnalyticsDep,
) -> list[InboxItem]:
    """The items read from deployments, specs, incidents and budgets (#617)."""
    return source_items(
        session, principal=principal, specs=specs, incidents=incidents, analytics=analytics
    )


async def get_items(
    session: DbSession,
    service: ServiceDep,
    principal: ReaderDep,
    actor: DeciderDep,
    sources: Annotated[list[InboxItem], Depends(get_source_items)],
) -> list[InboxItem]:
    approvals = await service.list(
        workspace_id=principal.workspace_id, actor=actor, status=GateStatus.PENDING, mine=True
    )
    return inbox_items(session, principal=principal, approvals=approvals, sources=sources)


ItemsDep = Annotated[list[InboxItem], Depends(get_items)]


def _after(cursor: str) -> tuple[bool, datetime, str]:
    """The :func:`sort_key` of the item the last page ended on."""
    try:
        urgency, since, item_id = cursor.split("|", 2)
        if urgency not in ("blocking", "normal"):
            raise ValueError(urgency)
        return urgency != "blocking", datetime.fromisoformat(since), item_id
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="invalid cursor"
        ) from None


@router.get("", response_model=InboxPage)
async def list_inbox(
    items: ItemsDep,
    include: Annotated[Literal["dismissed"] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> InboxPage:
    if include is None:
        items = [i for i in items if i.state == "open"]
    if cursor:
        after = _after(cursor)
        items = [i for i in items if sort_key(i) > after]
    page = items[:limit]
    more = len(items) > limit
    last = page[-1] if page else None
    return InboxPage(
        items=page,
        next_cursor=(
            f"{last.urgency}|{last.waiting_since.isoformat()}|{last.id}" if more and last else None
        ),
    )


@router.get("/count", response_model=InboxCount)
async def count_inbox(items: ItemsDep) -> InboxCount:
    return InboxCount(count=sum(i.state == "open" for i in items))


@router.put("/items/{item_id}/state", status_code=status.HTTP_204_NO_CONTENT)
async def put_item_state(
    item_id: str,
    body: InboxItemStateIn,
    session: DbSession,
    principal: ReaderDep,
    items: ItemsDep,
) -> None:
    """Mark one of the caller's items; an item no longer waiting is not found."""
    if item_id not in {i.id for i in items}:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no such inbox item")
    set_item_state(
        session,
        workspace_id=principal.workspace_id,
        user_id=principal.user_id,
        item_id=item_id,
        state=body.state,
    )
