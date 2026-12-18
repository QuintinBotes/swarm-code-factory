"""Where a run's task stands on the board, moved as the run starts and ends (#652)."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_db.models.enums import RunStatus, TaskStatus
from scf_db.models.planning import Task
from scf_db.models.runs import AgentRun

_AFTER_RUN = {
    RunStatus.SUCCEEDED: TaskStatus.IN_REVIEW,
    RunStatus.ESCALATED: TaskStatus.BLOCKED,
    RunStatus.FAILED: TaskStatus.BLOCKED,
    RunStatus.CANCELLED: TaskStatus.READY,
}


def board_status(status: RunStatus, state: str | None = None) -> TaskStatus:
    """The board status of a task whose run has ``status``, and for a workflow run ``state``."""
    if status == RunStatus.SUCCEEDED and state in ("merged", "closed"):
        return TaskStatus.DONE
    if status == RunStatus.RUNNING and state in ("pr_opened", "awaiting_review"):
        return TaskStatus.IN_REVIEW
    return _AFTER_RUN.get(status, TaskStatus.IN_PROGRESS)


def move_run_task(
    session: Session,
    workspace_id: uuid.UUID,
    task_id: uuid.UUID | None,
    to: TaskStatus,
    *,
    given: TaskStatus | None = None,
) -> None:
    """Move a run's task to ``to``; the caller commits.

    ``given`` is the status the run last gave the task: any other is a person's, and
    stays. ``None`` is a run that starts, which leaves a finished task alone.
    """
    if task_id is None or to == given:
        return
    task = session.scalar(
        select(Task)
        .where(Task.id == task_id, Task.workspace_id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if task is None:
        return
    if given is None:
        if task.status in (TaskStatus.DONE, TaskStatus.CANCELLED):
            return
    elif task.status != given:
        return
    task.status = to


def agent_run_started(session: Session, run: AgentRun) -> None:
    """Move the task of a run outside a workflow run, which moves its own, to in progress."""
    if run.workflow_run_id is None:
        move_run_task(session, run.workspace_id, run.task_id, TaskStatus.IN_PROGRESS)


def agent_run_ended(session: Session, run: AgentRun) -> None:
    """Move the task of a run outside a workflow run by how it ended, unless a person did."""
    if run.workflow_run_id is None:
        to = board_status(run.status)
        move_run_task(session, run.workspace_id, run.task_id, to, given=TaskStatus.IN_PROGRESS)
