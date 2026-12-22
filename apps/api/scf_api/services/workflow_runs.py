"""The workspace's governed runs, with their station, attempts and cost (#616)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.orm import Session

from scf_api.schemas.workflow_runs import WorkflowRunPage, WorkflowRunSummary
from scf_contracts import WorkflowState
from scf_db.models import (
    AgentRun,
    CostEvent,
    SubAgentRun,
    Task,
    WorkflowRun,
    WorkflowStationVisit,
)
from scf_db.models.enums import RunStatus
from scf_obs.analytics.factory import PRIMARY_ROLE

__all__ = ["cursor_after", "list_runs_by_update", "list_workflow_runs", "parse_cursor"]

_FINISHED = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
#: The station of each feature state; a state a run stops in has none of its own.
_STATIONS: dict[str, str] = {
    **dict.fromkeys(
        (
            WorkflowState.CREATED,
            WorkflowState.SPEC_DRAFTING,
            WorkflowState.CLARIFICATION,
            WorkflowState.SPEC_REVIEW,
        ),
        "spec",
    ),
    **dict.fromkeys(
        (
            WorkflowState.SPEC_APPROVED,
            WorkflowState.PLAN_DRAFTING,
            WorkflowState.PLAN_REVIEW,
            WorkflowState.TASK_GENERATION,
            WorkflowState.TASK_READY,
        ),
        "plan",
    ),
    WorkflowState.EXECUTING: "build",
    WorkflowState.VERIFYING: "verify",
    **dict.fromkeys((WorkflowState.PR_OPENED, WorkflowState.AWAITING_REVIEW), "review"),
    **dict.fromkeys((WorkflowState.MERGED, WorkflowState.CLOSED), "done"),
}
#: The feature states a person moves a run on from.
_WAITS = (WorkflowState.SPEC_REVIEW, WorkflowState.PLAN_REVIEW, WorkflowState.AWAITING_REVIEW)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def parse_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    """Where the next page starts; ``ValueError`` when ``cursor`` is not one."""
    created, _, run_id = cursor.partition("|")
    return _utc(datetime.fromisoformat(created)), uuid.UUID(run_id)


def _repository(task: Task) -> str | None:
    """The repository ``task`` changes first, as the worker picks it."""
    targets = [t for t in task.repo_targets or [] if isinstance(t, dict)]
    primary = [t for t in targets if t.get("role") == "primary"]
    return next((t.get("repo") for t in primary + targets), None)


def _station(run: WorkflowRun) -> str | None:
    if run.context.get("dsl_version") == "2":
        return run.current_state  # a line's states are its stations
    transitions = run.context.get("transitions") or []
    for state in (run.current_state, *(t.get("from_state") for t in reversed(transitions))):
        if state in _STATIONS:
            return _STATIONS[state]
    return None


def _station_since(run: WorkflowRun, station: str | None) -> datetime | None:
    """When the run last came to ``station``, where it is now."""
    line = run.context.get("dsl_version") == "2"
    here: str | None = None if line else _STATIONS[WorkflowState.CREATED]
    since: str | None = _utc(run.started_at or run.created_at).isoformat()
    for transition in run.context.get("transitions") or []:
        state = transition.get("to_state")
        came_to = state if line else _STATIONS.get(state)
        # A state without a station, such as a pause, leaves the run at its last one.
        if came_to is not None and came_to != here:
            here, since = came_to, transition.get("at")
    if here is None:
        here = station  # a line run still at its first station
    return _utc(datetime.fromisoformat(since)) if since and here == station else None


def _costs(
    session: Session, workspace_id: uuid.UUID, run_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[float | None, int]]:
    """Each run's priced ledger cost and unpriced call count.

    A call is a run's by its workflow run id, or through its agent run or the agent
    run that spawned that one.
    """
    owner: dict[uuid.UUID | None, uuid.UUID] = {
        agent_run_id: workflow_run_id
        for agent_run_id, workflow_run_id in session.execute(
            select(AgentRun.id, AgentRun.workflow_run_id).where(
                AgentRun.workspace_id == workspace_id, AgentRun.workflow_run_id.in_(run_ids)
            )
        )
        if workflow_run_id is not None
    }
    for child, parent in session.execute(
        select(SubAgentRun.agent_run_id, SubAgentRun.parent_agent_run_id).where(
            SubAgentRun.workspace_id == workspace_id,
            SubAgentRun.parent_agent_run_id.in_(list(owner)),
        )
    ):
        if child is not None:
            owner.setdefault(child, owner[parent])
    totals: dict[uuid.UUID, tuple[float | None, int]] = dict.fromkeys(run_ids, (None, 0))
    for workflow_run_id, agent_run_id, usd, calls, priced in session.execute(
        select(
            CostEvent.workflow_run_id,
            CostEvent.agent_run_id,
            func.sum(CostEvent.cost_usd),
            func.count(CostEvent.id),
            func.count(CostEvent.price_id),
        )
        .where(
            CostEvent.workspace_id == workspace_id,
            or_(
                CostEvent.workflow_run_id.in_(run_ids),
                CostEvent.agent_run_id.in_(list(owner)),
            ),
        )
        .group_by(CostEvent.workflow_run_id, CostEvent.agent_run_id)
    ):
        run_id = owner[agent_run_id] if workflow_run_id not in totals else workflow_run_id
        cost, unpriced = totals[run_id]
        if priced:
            cost = (cost or 0.0) + float(usd)
        totals[run_id] = (cost, unpriced + calls - priced)
    return totals


def list_workflow_runs(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    state: str | None,
    repository: str | None,
    active: bool | None,
    limit: int,
    after: tuple[datetime, uuid.UUID] | None,
) -> WorkflowRunPage:
    """A page of the workspace's runs, newest first."""
    stmt = select(WorkflowRun, Task).join(Task, Task.id == WorkflowRun.task_id)
    stmt = stmt.where(WorkflowRun.workspace_id == workspace_id)
    if state is not None:
        stmt = stmt.where(WorkflowRun.current_state == state)
    if active is not None:
        finished = WorkflowRun.status.in_(_FINISHED)
        stmt = stmt.where(~finished if active else finished)
    if repository is not None:
        # The JSON text of the task's targets, spelt alike by Postgres and SQLite.
        targets = func.lower(cast(Task.repo_targets, String))
        stmt = stmt.where(targets.contains(f'"repo": "{repository.lower()}"', autoescape=True))
    if after is not None:
        created, run_id = after
        stmt = stmt.where(
            or_(
                WorkflowRun.created_at < created,
                and_(WorkflowRun.created_at == created, WorkflowRun.id < run_id),
            )
        )
    newest = (WorkflowRun.created_at.desc(), WorkflowRun.id.desc())
    found = session.execute(stmt.order_by(*newest).limit(limit + 1)).all()
    rows = found[:limit]
    ids = [run.id for run, _ in rows]
    attempts = dict(
        session.execute(
            select(AgentRun.workflow_run_id, func.count(AgentRun.id))
            .where(AgentRun.workflow_run_id.in_(ids), AgentRun.role == PRIMARY_ROLE)
            .group_by(AgentRun.workflow_run_id)
        ).all()
    )
    costs = _costs(session, workspace_id, ids)
    at_gate = set(
        session.scalars(
            select(WorkflowStationVisit.workflow_run_id).where(
                WorkflowStationVisit.workflow_run_id.in_(ids),
                WorkflowStationVisit.status == "waiting",
            )
        )
    )
    last = rows[-1][0] if len(found) > limit else None
    return WorkflowRunPage(
        items=[
            WorkflowRunSummary(
                id=run.id,
                task_id=run.task_id,
                title=task.title,
                repository=_repository(task),
                state=run.current_state,
                status=run.status.value,
                station=_station(run),
                station_since=_station_since(run, _station(run)),
                waiting_on_person=run.status not in _FINISHED
                and (
                    run.status == RunStatus.ESCALATED
                    or run.current_state in _WAITS
                    or run.id in at_gate
                ),
                started_at=_utc(run.started_at or run.created_at),
                updated_at=_utc(run.updated_at),
                attempts=attempts.get(run.id, 0),
                cost_usd=costs[run.id][0],
                unpriced_calls=costs[run.id][1],
            )
            for run, task in rows
        ],
        next_cursor=f"{_utc(last.created_at).isoformat()}|{last.id}" if last else None,
    )


def cursor_after(run: WorkflowRun) -> str:
    """The cursor of the page that follows ``run`` in :func:`list_runs_by_update`."""
    return f"{_utc(run.updated_at).isoformat()}|{run.id}"


def list_runs_by_update(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    statuses: Sequence[RunStatus] | None,
    context_path: tuple[str, ...],
    context_id: str | None,
    updated_since: datetime | None,
    limit: int,
    after: tuple[datetime, uuid.UUID] | None,
) -> tuple[list[WorkflowRun], int, bool]:
    """A page of the workspace's runs, last updated first, for A2A's ListTasks (#211).

    Returns the page, how many runs match in all, and whether more follow.
    ``context_id`` matches what a run keeps at ``context_path``, or the board task of a
    run that keeps nothing there.
    """
    where = [WorkflowRun.workspace_id == workspace_id]
    if statuses is not None:
        where.append(WorkflowRun.status.in_(statuses))
    if updated_since is not None:
        where.append(WorkflowRun.updated_at >= _utc(updated_since))
    if context_id is not None:
        kept = WorkflowRun.context[context_path].as_string()
        try:
            task_id = uuid.UUID(context_id)
        except ValueError:
            where.append(kept == context_id)
        else:
            where.append(
                or_(kept == context_id, and_(kept.is_(None), WorkflowRun.task_id == task_id))
            )
    total = session.scalar(select(func.count(WorkflowRun.id)).where(*where)) or 0
    stmt = select(WorkflowRun).where(*where)
    if after is not None:
        updated, run_id = after
        stmt = stmt.where(
            or_(
                WorkflowRun.updated_at < updated,
                and_(WorkflowRun.updated_at == updated, WorkflowRun.id < run_id),
            )
        )
    newest = (WorkflowRun.updated_at.desc(), WorkflowRun.id.desc())
    found = list(session.scalars(stmt.order_by(*newest).limit(limit + 1)))
    return found[:limit], total, len(found) > limit
