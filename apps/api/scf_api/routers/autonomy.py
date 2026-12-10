"""How ready each repository is for policy to approve its gates (ADR-0021, #615).

* ``GET /autonomy/agreement``: per repository and gate, how often the auto-approver, in
  shadow, would have decided as the person did.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal
from scf_api.routers._rbac import require_permission
from scf_api.services.auto_approver import RepositoryAgreement, agreement

router = APIRouter(prefix="/autonomy", tags=["autonomy"])

ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]


class AutonomyAgreement(BaseModel):
    repositories: list[RepositoryAgreement]


@router.get("/agreement", response_model=AutonomyAgreement)
def get_agreement(principal: ReaderDep, session: DbSession) -> AutonomyAgreement:
    """Over every decision people made in the caller's workspace since shadow began."""
    return AutonomyAgreement(repositories=agreement(session, principal.workspace_id))


__all__ = ["router"]
