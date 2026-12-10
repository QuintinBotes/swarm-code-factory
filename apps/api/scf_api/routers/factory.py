"""Pause, stop and resume the factory (#610).

* ``GET  /factory/status``: whether the caller's workspace is paused, and why.
* ``POST /factory/pause``: pause the workspace, one repository, or everything (admin).
* ``POST /factory/resume``: lift that pause (admin, a person).

``everywhere`` is the global stop. The API refuses it when the deployment has another
workspace, whose admin this caller is not; ``scf-cli factory pause --everywhere`` on the
host stops them all.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal, get_current_principal
from scf_api.routers._rbac import require_permission
from scf_api.services import factory_pause
from scf_db.factory_pause import autonomy_disabled
from scf_db.models import FactoryStop

router = APIRouter(
    prefix="/factory", tags=["factory"], dependencies=[Depends(get_current_principal)]
)

ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]
AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]


def get_wake_worker() -> Callable[[list[uuid.UUID]], None]:
    """What tells the worker of a pause or a resume (override in tests)."""
    return factory_pause.wake_worker


WakeDep = Annotated[Callable[[list[uuid.UUID]], None], Depends(get_wake_worker)]


class Scope(BaseModel):
    """What to pause or resume: the caller's workspace unless one of these is given."""

    model_config = ConfigDict(extra="forbid")

    #: One of the workspace's repository connections.
    repository_id: uuid.UUID | None = None
    #: Every workspace: the kill switch.
    everywhere: bool = False

    @model_validator(mode="after")
    def _one_scope(self) -> Scope:
        if self.everywhere and self.repository_id is not None:
            raise ValueError("give repository_id or everywhere, not both")
        return self


class PauseIn(Scope):
    reason: str = Field(min_length=1, max_length=500)
    #: Also cancel runs at their next checkpoint and empty the integration queues.
    cancel_in_flight: bool = False


class ResumeIn(Scope):
    reason: str | None = Field(default=None, max_length=500)


class PauseOut(BaseModel):
    """One pause in force over the caller's workspace."""

    scope: Literal["every_workspace", "workspace", "repository"]
    repository_id: uuid.UUID | None
    #: What it covers, in words.
    covers: str
    reason: str
    paused_by: str
    paused_at: datetime
    cancel_in_flight: bool


class FactoryStatus(BaseModel):
    #: Whether anything is paused: the workspace, some repository, or everything.
    paused: bool
    #: The global stop is in force, or ``SCF_AUTONOMY_DISABLED`` is set.
    kill_switch: bool
    #: ``SCF_AUTONOMY_DISABLED`` is set: people approve everything, whatever the levels say.
    autonomy_disabled: bool
    pauses: list[PauseOut]


class PausedOut(FactoryStatus):
    #: What ``cancel_in_flight`` did.
    cancelled_runs: list[uuid.UUID] = Field(default_factory=list)
    #: Runs the engine could not be told to cancel; they stay parked while paused.
    cancel_failed_runs: list[uuid.UUID] = Field(default_factory=list)


def _status(session: DbSession, workspace_id: uuid.UUID) -> FactoryStatus:
    pauses = []
    stopped = False
    for row, covers in factory_pause.recent(session, workspace_id):
        stop = isinstance(row, FactoryStop)
        stopped = stopped or stop
        repository_id = None if isinstance(row, FactoryStop) else row.repository_connection_id
        pauses.append(
            PauseOut(
                scope="every_workspace"
                if stop
                else ("repository" if repository_id else "workspace"),
                repository_id=repository_id,
                covers=covers,
                reason=row.reason,
                paused_by=row.paused_by,
                paused_at=row.paused_at,
                cancel_in_flight=row.cancel_in_flight,
            )
        )
    disabled = autonomy_disabled()
    return FactoryStatus(
        paused=bool(pauses),
        kill_switch=stopped or disabled,
        autonomy_disabled=disabled,
        pauses=pauses,
    )


def _workspace(session: DbSession, principal: Principal, scope: Scope) -> uuid.UUID | None:
    """The workspace the call covers; ``None`` is every workspace."""
    if not scope.everywhere:
        return principal.workspace_id
    try:
        factory_pause.require_sole_workspace(session)
    except factory_pause.OperatorRequired as exc:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "this deployment has other workspaces; use scf-cli factory on the host",
        ) from exc
    return None


def _actor(principal: Principal) -> factory_pause.Actor:
    return factory_pause.Actor(ref=f"user:{principal.user_id}", user_id=principal.user_id)


@router.get("/status", response_model=FactoryStatus)
def get_status(principal: ReaderDep, session: DbSession) -> FactoryStatus:
    """Whether the factory runs for the caller's workspace, and what is paused."""
    return _status(session, principal.workspace_id)


@router.post("/pause", response_model=PausedOut)
def pause(principal: AdminDep, session: DbSession, wake: WakeDep, body: PauseIn) -> PausedOut:
    """Stop new runs, automatic integration and policy-released deploys; runs in flight park."""
    workspace_id = _workspace(session, principal, body)
    try:
        done = factory_pause.pause(
            session,
            workspace_id=workspace_id,
            repository_id=body.repository_id,
            actor=_actor(principal),
            reason=body.reason,
            cancel_in_flight=body.cancel_in_flight,
        )
    except factory_pause.RepositoryNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such repository") from exc
    wake([])
    return PausedOut(
        **_status(session, principal.workspace_id).model_dump(),
        cancelled_runs=done.cancelled,
        cancel_failed_runs=done.failed,
    )


@router.post("/resume", response_model=FactoryStatus)
def resume(principal: AdminDep, session: DbSession, wake: WakeDep, body: ResumeIn) -> FactoryStatus:
    """Lift the pause at exactly this scope; parked runs go on, and queued issues start."""
    if not principal.decides:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only a person resumes the factory")
    workspace_id = _workspace(session, principal, body)
    if not factory_pause.resume(
        session,
        workspace_id=workspace_id,
        repository_id=body.repository_id,
        actor=_actor(principal),
        reason=body.reason,
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not paused")
    wake(factory_pause.workspaces_to_wake(session, workspace_id))
    return _status(session, principal.workspace_id)
