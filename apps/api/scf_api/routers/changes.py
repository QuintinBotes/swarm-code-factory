"""The changes router (#618).

* ``GET /changes``: the caller's workspace's landed and closed changes in a window.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal, get_current_principal
from scf_api.routers._rbac import require_permission
from scf_api.routers.observability import FactoryReaderDep, OutcomeStoreDep
from scf_api.services.changes import ChangeList, list_changes
from scf_obs.analytics.factory import DEFAULT_WINDOW_DAYS

router = APIRouter(tags=["changes"], dependencies=[Depends(get_current_principal)])

ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]


@router.get("/changes", response_model=ChangeList)
def get_changes(
    principal: ReaderDep,
    session: DbSession,
    reader: FactoryReaderDep,
    outcomes: OutcomeStoreDep,
    since: Annotated[datetime | None, Query()] = None,
    until: Annotated[datetime | None, Query()] = None,
    repository: Annotated[str | None, Query(max_length=255)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ChangeList:
    """Newest first, over ``[since, until)``: the last 30 days when not given."""
    # A time without an offset is UTC, as ``/observability/analytics/factory`` reads it.
    since, until = (t.replace(tzinfo=UTC) if t and t.tzinfo is None else t for t in (since, until))
    until = until or datetime.now(UTC)
    since = since or until - timedelta(days=DEFAULT_WINDOW_DAYS)
    if since >= until:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="since must precede until"
        )
    return list_changes(
        session,
        reader,
        outcomes,
        workspace_id=principal.workspace_id,
        since=since,
        until=until,
        repository=repository,
        limit=limit,
        offset=offset,
    )
