"""How ready each repository is for policy to approve its gates (ADR-0021, #615).

* ``GET /autonomy/agreement``: per repository and gate, how often the auto-approver, in
  shadow, would have decided as the person did.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal
from scf_api.routers._rbac import require_permission
from scf_api.services.audit import SqlAuditWriter
from scf_api.services.auto_approver import RepositoryAgreement, agreement
from scf_contracts.audit import AuditEvent
from scf_contracts.automation import IntakeSettings
from scf_db.models import Workspace

router = APIRouter(prefix="/autonomy", tags=["autonomy"])

ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]
AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]


@router.get("/intake")
def get_intake(principal: ReaderDep, session: DbSession) -> IntakeSettings:
    workspace = session.get(Workspace, principal.workspace_id)
    if workspace is None:
        raise HTTPException(404, "Workspace not found")
    return IntakeSettings.model_validate(workspace.settings.get("intake", {}))


@router.put("/intake")
def set_intake(body: IntakeSettings, principal: AdminDep, session: DbSession) -> IntakeSettings:
    workspace = session.get(Workspace, principal.workspace_id, with_for_update=True)
    if workspace is None:
        raise HTTPException(404, "Workspace not found")
    settings = body.model_dump(mode="json")
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=workspace.id,
            actor_id=principal.user_id,
            action="autonomy.intake_changed",
            before=workspace.settings.get("intake"),
            after=settings,
        )
    )
    workspace.settings = {**workspace.settings, "intake": settings}
    session.commit()
    return body


class AutonomyAgreement(BaseModel):
    repositories: list[RepositoryAgreement]


@router.get("/agreement", response_model=AutonomyAgreement)
def get_agreement(principal: ReaderDep, session: DbSession) -> AutonomyAgreement:
    """Over every decision people made in the caller's workspace since shadow began."""
    return AutonomyAgreement(repositories=agreement(session, principal.workspace_id))


__all__ = ["router"]
