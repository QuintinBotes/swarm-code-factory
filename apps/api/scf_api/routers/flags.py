"""Workspace feature flags bound to a change, and the stale-flag report (#225).

* ``POST  /flags``                    — create a flag (write)
* ``GET   /flags``                    — the workspace's flags, archived ones on request
* ``GET   /flags/stale``              — live flags whose state last changed over ``days`` ago
* ``GET   /flags/{flag_id}``          — one flag
* ``PATCH /flags/{flag_id}``          — turn it, change its rollout or its change (write)
* ``POST  /flags/{flag_id}/archive``  — archive it; it then evaluates to off (write)

Reads need the read permission. Every read and write is scoped to the caller's
workspace: another workspace's flag answers 404. Each change writes an audit entry
with the actor and the flag's state before and after. Evaluation is the pure
:func:`scf_deploy.flags.evaluate_flag`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_api.auth.rbac import Permission
from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.routers._rbac import require_permission
from scf_api.schemas.flags import ChangeRef, FlagCreate, FlagOut, FlagUpdate
from scf_api.services.audit import SqlAuditWriter
from scf_contracts.audit import AuditEvent
from scf_db.base import in_workspace
from scf_db.models import FeatureFlag

router = APIRouter(prefix="/flags", tags=["flags"], dependencies=[Depends(get_current_principal)])

ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]
WriterDep = Annotated[Principal, Depends(require_permission(Permission.WRITE))]
SessionDep = Annotated[Session, Depends(get_db)]

#: A flag nobody has turned for this many days is reported stale unless ``days`` says otherwise.
STALE_DAYS = 30


def _out(flag: FeatureFlag) -> FlagOut:
    change = (
        ChangeRef(repository=flag.change_repository, commit=flag.change_commit)
        if flag.change_repository and flag.change_commit
        else None
    )
    return FlagOut(
        id=flag.id,
        key=flag.key,
        enabled=flag.enabled,
        rollout_percent=flag.rollout_percent,
        change=change,
        state_changed_at=flag.state_changed_at,
        archived_at=flag.archived_at,
        created_at=flag.created_at,
    )


def _state(flag: FeatureFlag) -> dict[str, Any]:
    return {
        "key": flag.key,
        "enabled": flag.enabled,
        "rollout_percent": flag.rollout_percent,
        "change_repository": flag.change_repository,
        "change_commit": flag.change_commit,
        "archived": flag.archived_at is not None,
    }


def _audit(
    session: Session,
    principal: Principal,
    flag: FeatureFlag,
    action: str,
    before: dict[str, Any] | None,
) -> None:
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action=f"feature_flag.{action}",
            actor_id=principal.user_id,
            target_type="feature_flag",
            target_id=flag.id,
            before=before,
            after=_state(flag),
        )
    )


def _owned(session: Session, principal: Principal, flag_id: uuid.UUID) -> FeatureFlag:
    flag = in_workspace(session, FeatureFlag, flag_id, principal.workspace_id)
    if flag is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "flag not found")
    return flag


def _live(session: Session, principal: Principal, flag_id: uuid.UUID) -> FeatureFlag:
    flag = _owned(session, principal, flag_id)
    if flag.archived_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "the flag is archived")
    return flag


@router.post("", response_model=FlagOut, status_code=status.HTTP_201_CREATED)
def create_flag(body: FlagCreate, principal: WriterDep, session: SessionDep) -> FlagOut:
    taken = session.scalar(
        select(FeatureFlag.id).where(
            FeatureFlag.workspace_id == principal.workspace_id, FeatureFlag.key == body.key
        )
    )
    if taken is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"a flag {body.key!r} exists")
    flag = FeatureFlag(
        workspace_id=principal.workspace_id,
        key=body.key,
        enabled=body.enabled,
        rollout_percent=body.rollout_percent,
        change_repository=body.change.repository if body.change else None,
        change_commit=body.change.commit if body.change else None,
        state_changed_at=datetime.now(UTC),
    )
    session.add(flag)
    session.flush()
    _audit(session, principal, flag, "created", None)
    session.commit()
    session.refresh(flag)
    return _out(flag)


@router.get("", response_model=list[FlagOut])
def list_flags(
    principal: ReaderDep,
    session: SessionDep,
    include_archived: Annotated[bool, Query()] = False,
) -> list[FlagOut]:
    query = select(FeatureFlag).where(FeatureFlag.workspace_id == principal.workspace_id)
    if not include_archived:
        query = query.where(FeatureFlag.archived_at.is_(None))
    return [_out(f) for f in session.scalars(query.order_by(FeatureFlag.key))]


@router.get("/stale", response_model=list[FlagOut])
def stale_flags(
    principal: ReaderDep,
    session: SessionDep,
    days: Annotated[int, Query(ge=1, le=3650)] = STALE_DAYS,
) -> list[FlagOut]:
    """Live flags whose state or rollout last changed more than ``days`` ago, oldest first."""
    cutoff = datetime.now(UTC) - timedelta(days=days)
    rows = session.scalars(
        select(FeatureFlag)
        .where(
            FeatureFlag.workspace_id == principal.workspace_id,
            FeatureFlag.archived_at.is_(None),
            FeatureFlag.state_changed_at < cutoff,
        )
        .order_by(FeatureFlag.state_changed_at)
    )
    return [_out(f) for f in rows]


@router.get("/{flag_id}", response_model=FlagOut)
def get_flag(flag_id: uuid.UUID, principal: ReaderDep, session: SessionDep) -> FlagOut:
    return _out(_owned(session, principal, flag_id))


@router.patch("/{flag_id}", response_model=FlagOut)
def update_flag(
    flag_id: uuid.UUID, body: FlagUpdate, principal: WriterDep, session: SessionDep
) -> FlagOut:
    flag = _live(session, principal, flag_id)
    before = _state(flag)
    given = body.model_fields_set
    if "enabled" in given and body.enabled is not None:
        flag.enabled = body.enabled
    if "rollout_percent" in given and body.rollout_percent is not None:
        flag.rollout_percent = body.rollout_percent
    if "change" in given:
        flag.change_repository = body.change.repository if body.change else None
        flag.change_commit = body.change.commit if body.change else None
    after = _state(flag)
    if after == before:
        return _out(flag)
    if (after["enabled"], after["rollout_percent"]) != (
        before["enabled"],
        before["rollout_percent"],
    ):
        flag.state_changed_at = datetime.now(UTC)
    _audit(session, principal, flag, "updated", before)
    session.commit()
    session.refresh(flag)
    return _out(flag)


@router.post("/{flag_id}/archive", response_model=FlagOut)
def archive_flag(flag_id: uuid.UUID, principal: WriterDep, session: SessionDep) -> FlagOut:
    flag = _live(session, principal, flag_id)
    before = _state(flag)
    flag.archived_at = flag.state_changed_at = datetime.now(UTC)
    _audit(session, principal, flag, "archived", before)
    session.commit()
    session.refresh(flag)
    return _out(flag)


__all__ = ["STALE_DAYS", "router"]
