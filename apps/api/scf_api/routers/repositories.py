"""What a connected repository lacks for an unattended run (#609).

* ``GET /repositories/{connection_id}/readiness`` — the list admission refuses a run with.

The connections themselves are managed under ``/integration/repositories``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal
from scf_api.enqueue import celery_app
from scf_api.routers._rbac import require_permission
from scf_api.services.repositories import RepositoryNotFound, find_repository

router = APIRouter(prefix="/repositories", tags=["repositories"])

ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]

READINESS_TASK = "scf.repository.readiness"
#: How long the worker may take: it fetches the mirror and starts a sandbox.
READINESS_TIMEOUT_S = 120.0


class ReadinessGap(BaseModel):
    code: str
    detail: str


class RepositoryReadiness(BaseModel):
    repository: str
    ready: bool
    gaps: list[ReadinessGap]


#: ``(workspace, repository, base branch) -> gaps``, as the worker finds them.
ReadinessCheck = Callable[[uuid.UUID, str, str], list[dict[str, str]]]


def check_readiness(workspace_id: uuid.UUID, repo: str, base: str) -> list[dict[str, str]]:
    pending = celery_app().send_task(
        READINESS_TASK,
        args=[str(workspace_id), repo, base],
        queue="forge",
        expires=READINESS_TIMEOUT_S,  # a request no one waits for any more is not run
    )
    try:
        gaps: list[dict[str, str]] = pending.get(timeout=READINESS_TIMEOUT_S)
        return gaps
    finally:
        pending.forget()


def get_readiness_check() -> ReadinessCheck:
    return check_readiness


CheckDep = Annotated[ReadinessCheck, Depends(get_readiness_check)]


@router.get("/{connection_id}/readiness", response_model=RepositoryReadiness)
def get_readiness(
    connection_id: uuid.UUID, principal: ReaderDep, session: DbSession, check: CheckDep
) -> RepositoryReadiness:
    """Whether the repository could run unattended, and every gap if not.

    The reviewer and the adversary are read from the workspace's roles; a run also
    counts its project's own.
    """
    try:
        row = find_repository(session, principal.workspace_id, connection_id, active=True)
    except RepositoryNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "repository connection not found") from None
    try:
        gaps = check(row.workspace_id, row.name, row.default_branch)
    except Exception as exc:  # a timeout, or the task failed: the worker could not answer
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail="worker_unavailable"
        ) from exc
    return RepositoryReadiness(
        repository=row.name, ready=not gaps, gaps=[ReadinessGap(**gap) for gap in gaps]
    )
