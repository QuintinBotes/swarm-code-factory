"""``GET`` / ``PUT /workspace/retention``: how long the caller's workspace keeps data (#949).

Nothing is deleted until an admin sets a number of days. The worker's daily
``scf.retention.sweep`` applies it.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal
from scf_api.routers._rbac import require_permission
from scf_api.services.audit import SqlAuditWriter
from scf_contracts.audit import AuditEvent, AuditSeverity
from scf_db.models import WorkspaceRetention

router = APIRouter(prefix="/workspace", tags=["workspace"])

AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]
Days = Annotated[int, Field(ge=1, le=3650)]


class RetentionSetting(BaseModel):
    """Both are required, so that leaving one out never changes it unnoticed."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    #: Days to keep a finished run's events, recordings and steps; ``null`` keeps them.
    run_log_days: Days | None
    #: Days to keep the search content of a source that no longer syncs; ``null`` keeps it.
    index_days: Days | None


@router.get("/retention", response_model=RetentionSetting, summary="How long data is kept.")
def get_retention(principal: AdminDep, session: DbSession) -> RetentionSetting:
    row = session.scalar(
        select(WorkspaceRetention).where(WorkspaceRetention.workspace_id == principal.workspace_id)
    )
    if row is None:
        return RetentionSetting(run_log_days=None, index_days=None)
    return RetentionSetting.model_validate(row)


@router.put("/retention", response_model=RetentionSetting, summary="Set how long data is kept.")
def put_retention(
    body: RetentionSetting, principal: AdminDep, session: DbSession
) -> RetentionSetting:
    row = session.scalar(
        select(WorkspaceRetention).where(WorkspaceRetention.workspace_id == principal.workspace_id)
    )
    if row is None:
        row = WorkspaceRetention(workspace_id=principal.workspace_id)
        session.add(row)
    before = {"run_log_days": row.run_log_days, "index_days": row.index_days}
    row.run_log_days, row.index_days = body.run_log_days, body.index_days
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action="workspace.retention_updated",
            actor_id=principal.user_id,
            target_type="workspace",
            target_id=principal.workspace_id,
            severity=AuditSeverity.WARNING.value,
            details={"before": before, "after": body.model_dump()},
        )
    )
    session.commit()
    return body
