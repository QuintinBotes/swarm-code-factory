"""The caller's own workspace as a whole (#949).

* ``GET /workspace/export`` — everything it holds, as NDJSON, without its secrets.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy import Engine

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal, SettingsDep
from scf_api.routers._rbac import require_permission
from scf_api.services.audit import SqlAuditWriter
from scf_api.services.workspace_export import iter_export
from scf_contracts.audit import AuditEvent, AuditSeverity

router = APIRouter(prefix="/workspace", tags=["workspace"])

AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]


@router.get("/export", summary="Stream everything the workspace holds, without its secrets.")
def export_workspace(
    principal: AdminDep, session: DbSession, settings: SettingsDep
) -> StreamingResponse:
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action="workspace.exported",
            actor_id=principal.user_id,
            target_type="workspace",
            target_id=principal.workspace_id,
            severity=AuditSeverity.WARNING.value,
        )
    )
    session.commit()  # recorded whether or not the download completes
    bind = session.get_bind()
    engine = bind if isinstance(bind, Engine) else bind.engine
    return StreamingResponse(
        iter_export(engine, principal.workspace_id, Path(settings.spec_root)),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="workspace-export.ndjson"'},
    )
