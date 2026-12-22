"""Background tasks that failed for good: an admin lists, retries or discards them (#950).

* ``GET /failed-tasks`` — the caller's workspace's, newest failure first.
* ``POST /failed-tasks/{failed_task_id}/retry`` — send the task again. It may have done
  part of its work before it failed, so the caller must acknowledge that.
* ``POST /failed-tasks/{failed_task_id}/discard`` — close it without running it.

A task that belongs to no known workspace is shown only where the deployment has a single
workspace. Retry and discard are audited, and each row can be closed once.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal
from scf_api.enqueue import RETRY_HEADER, celery_app
from scf_api.routers._rbac import require_permission
from scf_api.services.audit import SqlAuditWriter
from scf_contracts.audit import AuditEvent
from scf_db.models import FailedTask, Workspace

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/failed-tasks", tags=["failed-tasks"])

AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]

_NEW_SYNC = "Start a new sync of the knowledge source instead: this one is recorded as failed."
#: Tasks that would not run again as they were, and what to do instead.
NOT_RETRYABLE = {
    "scf.agent.run": "Start a new run instead: this one may already have pushed its work.",
    "scf.knowledge.sync_source": _NEW_SYNC,
    "knowledge.delete_source": "Delete the knowledge source again instead: this deletion is "
    "recorded as failed.",
}


class FailedTaskOut(BaseModel):
    id: uuid.UUID
    task_name: str
    #: ``{"args": [...], "kwargs": {...}}``, redacted; ``None`` when too large to keep.
    arguments: dict[str, Any] | None
    error: str
    failures: int
    first_failed_at: datetime
    last_failed_at: datetime
    state: str
    resolved_at: datetime | None
    #: Why it cannot be retried; ``None`` when it can.
    retry_refused: str | None


class RetryIn(BaseModel):
    #: The task may have done part of its work already, and a retry does it again.
    acknowledge_repeat: Literal[True]


#: ``(task name, args, kwargs, task id)``: hands the task to the worker.
SendTask = Callable[[str, list[Any], dict[str, Any], str], None]


def send_task(
    name: str, args: list[Any], kwargs: dict[str, Any], task_id: str
) -> None:  # pragma: no cover - prod seam (broker)
    celery_app().send_task(
        name, args=args, kwargs=kwargs, task_id=task_id, headers={RETRY_HEADER: task_id}
    )


def get_send_task() -> SendTask:
    return send_task


SendDep = Annotated[SendTask, Depends(get_send_task)]


def _refusal(row: FailedTask) -> str | None:
    if row.state != "open":
        return f"It was already {row.state}."
    if row.task_name in NOT_RETRYABLE:
        return NOT_RETRYABLE[row.task_name]
    if row.arguments is None:
        return "Its arguments were too large to keep."
    if row.redacted:
        return "Its arguments held a secret, which was not kept."
    return None


def _out(row: FailedTask) -> FailedTaskOut:
    return FailedTaskOut(
        **{f: getattr(row, f) for f in FailedTaskOut.model_fields if f != "retry_refused"},
        retry_refused=_refusal(row),
    )


def _visible(session: Session, workspace_id: uuid.UUID) -> Any:
    """The caller's own; with one workspace, also those of the deployment as a whole."""
    own = FailedTask.workspace_id == workspace_id
    if session.scalar(select(func.count()).select_from(Workspace)) == 1:
        return own | FailedTask.workspace_id.is_(None)
    return own


@router.get("", response_model=list[FailedTaskOut])
def list_failed_tasks(
    principal: AdminDep,
    session: DbSession,
    state: Annotated[Literal["open", "retried", "discarded"], Query()] = "open",
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[FailedTaskOut]:
    rows = session.scalars(
        select(FailedTask)
        .where(_visible(session, principal.workspace_id), FailedTask.state == state)
        .order_by(FailedTask.last_failed_at.desc(), FailedTask.id)
        .limit(limit)
        .offset(offset)
    )
    return [_out(row) for row in rows]


def _locked(session: Session, principal: Principal, failed_task_id: uuid.UUID) -> FailedTask:
    """The open row, locked so that two admins cannot both close it."""
    row = session.scalar(
        select(FailedTask)
        .where(FailedTask.id == failed_task_id, _visible(session, principal.workspace_id))
        .with_for_update()
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "failed task not found")
    if row.state != "open":
        raise HTTPException(status.HTTP_409_CONFLICT, _refusal(row))
    return row


def _audit(
    session: Session, principal: Principal, row: FailedTask, action: str, **details: Any
) -> None:
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action=action,
            actor_id=principal.user_id,
            target_type="failed_task",
            target_id=row.id,
            details={"task": row.task_name, "failures": row.failures, **details},
        )
    )


def _close(row: FailedTask, principal: Principal, state: str) -> None:
    row.state, row.resolved_at, row.resolved_by = state, datetime.now(UTC), principal.user_id


@router.post("/{failed_task_id}/retry", response_model=FailedTaskOut)
def retry_failed_task(
    failed_task_id: uuid.UUID,
    body: RetryIn,
    principal: AdminDep,
    session: DbSession,
    send: SendDep,
) -> FailedTaskOut:
    """Send the task again, once; a new failure is kept as a new row."""
    row = _locked(session, principal, failed_task_id)
    if (refusal := _refusal(row)) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, refusal)
    arguments = row.arguments or {}
    task_id = str(uuid.uuid4())
    _close(row, principal, "retried")
    _audit(session, principal, row, "failed_task.retried", task_id=task_id)
    # Committed first: a crash here leaves a task unsent, never one that is sent twice.
    session.commit()
    try:
        send(row.task_name, arguments["args"], arguments["kwargs"], task_id)
    except Exception as exc:
        logger.exception("failed task %s could not be sent again", row.id)
        try:
            row.state, row.resolved_at, row.resolved_by = "open", None, None
            _audit(session, principal, row, "failed_task.retry_not_sent", task_id=task_id)
            session.commit()
        except IntegrityError:  # it failed again meanwhile, and that failure is open
            session.rollback()
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The queue did not confirm the retry. It most likely does not run; "
            "check before you retry again.",
        ) from exc
    return _out(row)


@router.post("/{failed_task_id}/discard", response_model=FailedTaskOut)
def discard_failed_task(
    failed_task_id: uuid.UUID, principal: AdminDep, session: DbSession
) -> FailedTaskOut:
    """Close it without running it again."""
    row = _locked(session, principal, failed_task_id)
    _close(row, principal, "discarded")
    _audit(session, principal, row, "failed_task.discarded")
    session.commit()
    return _out(row)
