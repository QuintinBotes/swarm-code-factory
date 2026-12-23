"""``POST /workspace/deletion``: delete the caller's workspace and all it owns (#949).

For an admin who types the workspace's exact name. Refused while runs, syncs or
deployments are unfinished. The worker deletes it; the audit record stays.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal
from scf_api.enqueue import celery_app
from scf_api.routers._rbac import require_permission
from scf_api.services.audit import SqlAuditWriter
from scf_api.services.workspace_deletion import DELETE_TASK, unfinished_work
from scf_contracts.audit import AuditEvent, AuditSeverity
from scf_db.models import Workspace

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/workspace", tags=["workspace"])

AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]


class WorkspaceDeletionIn(BaseModel):
    #: The workspace's name, typed exactly.
    confirm_name: str


class WorkspaceDeletionOut(BaseModel):
    workspace_id: uuid.UUID
    status: str = "queued"


#: ``(workspace, who asked, their label)``: hands the deletion to the worker.
Enqueue = Callable[[uuid.UUID, uuid.UUID, str], None]


def enqueue_deletion(
    workspace_id: uuid.UUID, actor_id: uuid.UUID, actor_label: str
) -> None:  # pragma: no cover - prod seam (broker)
    celery_app().send_task(DELETE_TASK, args=[str(workspace_id), str(actor_id), actor_label])


def get_enqueue() -> Enqueue:
    return enqueue_deletion


@router.post(
    "/deletion",
    response_model=WorkspaceDeletionOut,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Delete the workspace and everything it owns. This cannot be undone.",
)
def delete_workspace(
    body: WorkspaceDeletionIn,
    principal: AdminDep,
    session: DbSession,
    enqueue: Annotated[Enqueue, Depends(get_enqueue)],
) -> WorkspaceDeletionOut:
    workspace = session.get_one(Workspace, principal.workspace_id)
    if body.confirm_name != workspace.name:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "confirm_name is not the workspace's name"
        )
    if work := unfinished_work(session, workspace.id):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"message": "Stop this work first: pause the factory and cancel it.", **work},
        )
    label = f"user:{principal.email}" if principal.email else f"user:{principal.user_id}"
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=workspace.id,
            action="workspace.deletion_requested",
            actor_id=principal.user_id,
            actor_label=label,
            target_type="workspace",
            target_id=workspace.id,
            severity=AuditSeverity.CRITICAL.value,
            details={"name": workspace.name},
        )
    )
    session.commit()
    try:
        enqueue(workspace.id, principal.user_id, label)
    except Exception as exc:
        logger.exception("the deletion of workspace %s was not queued", workspace.id)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "queue_unavailable") from exc
    return WorkspaceDeletionOut(workspace_id=workspace.id)
