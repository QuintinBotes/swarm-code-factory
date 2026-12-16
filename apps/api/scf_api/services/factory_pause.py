"""Pause, stop and resume the factory, and say whether it runs (#610).

A pause covers one workspace or one of its repositories. The global stop covers every
workspace and is the kill switch. Each is a row in force until it is resumed
(:mod:`scf_db.factory_pause` is what every consumer asks), and each is audited in the
workspaces it covers.

:func:`pause` is the kill switch of #624: it drops every repository it covers to
``supervised``. Nothing here restores a level; an admin raises it again on a proposal.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from scf_api.services.autonomy import trip_fuses_where
from scf_contracts.audit import AuditEvent, AuditSeverity
from scf_contracts.exception_reasons import ExceptionReason
from scf_db.base import in_workspace
from scf_db.factory_pause import pauses_in_force, target_repos
from scf_db.models import (
    FactoryPause,
    FactoryStop,
    PMConnection,
    RepositoryConnection,
    Task,
    WorkflowRun,
    Workspace,
)
from scf_db.models.enums import RunStatus
from scf_db.paging import raise_page

logger = logging.getLogger(__name__)

#: What a refused start, a queue entry taken out and a cancelled run name as the reason.
FACTORY_PAUSED = "factory_paused"
_UNFINISHED = (RunStatus.PENDING, RunStatus.RUNNING, RunStatus.ESCALATED)


class FactoryPaused(RuntimeError):
    """Work may not start: the factory is paused where it would run."""


class RepositoryNotFound(LookupError):
    """The repository to pause is not one of the workspace's."""


class OperatorRequired(PermissionError):
    """A global stop from the API would reach another workspace: only the CLI may."""


@dataclass(frozen=True)
class Actor:
    """Who pauses or resumes: a user of the API, or a command run on the host."""

    ref: str
    user_id: uuid.UUID | None = None


@dataclass
class Cancelled:
    """What ``cancel_in_flight`` did to the runs a pause covers."""

    cancelled: list[uuid.UUID] = field(default_factory=list)
    #: Runs the engine could not be told to cancel; they still wait at the factory gate.
    failed: list[uuid.UUID] = field(default_factory=list)


def refuse_paused(session: Session, workspace_id: uuid.UUID, repos: list[str]) -> None:
    """Raise :class:`FactoryPaused` when a new run on ``repos`` may not start."""
    if pauses_in_force(session, workspace_id, repos):
        raise FactoryPaused(FACTORY_PAUSED)


def require_sole_workspace(session: Session) -> None:
    """The API's global stop may not reach past the caller's own workspace."""
    if (session.scalar(select(func.count()).select_from(Workspace)) or 0) > 1:
        raise OperatorRequired("this deployment has other workspaces")


def pause(
    session: Session,
    *,
    workspace_id: uuid.UUID | None,
    repository_id: uuid.UUID | None = None,
    actor: Actor,
    reason: str,
    cancel_in_flight: bool = False,
) -> Cancelled:
    """Pause a workspace, one repository, or (``workspace_id`` ``None``) everything; commits.

    Pausing what is paused already changes nothing but turning ``cancel_in_flight`` on.
    """
    connection = None
    if workspace_id is not None and repository_id is not None:
        connection = in_workspace(session, RepositoryConnection, repository_id, workspace_id)
        if connection is None:
            raise RepositoryNotFound(str(repository_id))
    rows = _in_force(session, workspace_id, repository_id)
    row: FactoryPause | FactoryStop
    new = not rows
    if rows:
        row = rows[0]
        row.cancel_in_flight = row.cancel_in_flight or cancel_in_flight
    else:
        common: dict[str, Any] = {
            "reason": reason,
            "paused_by": actor.ref,
            "paused_at": datetime.now(UTC),
            "cancel_in_flight": cancel_in_flight,
        }
        if workspace_id is None:
            row = FactoryStop(**common)
        else:
            row = FactoryPause(
                workspace_id=workspace_id, repository_connection_id=repository_id, **common
            )
        session.add(row)
    stop = workspace_id is None
    _audit(session, row, "factory.stopped" if stop else "factory.paused", actor, reason)
    cause = f"the factory was {'stopped' if stop else 'paused'}: {reason}"
    trip_fuses_where(session, workspace_id, repository_id, cause[:500])
    if stop and new:
        session.flush()
        for ws in session.scalars(select(Workspace.id)):
            raise_page(
                session, ws, ExceptionReason.KILL_SWITCH, key=f"stop:{row.id}", link="/inbox"
            )
    session.commit()
    if stop:
        logger.critical("the factory is stopped for every workspace by %s", actor.ref)
    if not cancel_in_flight:
        return Cancelled()
    return _cancel_runs(session, workspace_id, connection, actor)


def resume(
    session: Session,
    *,
    workspace_id: uuid.UUID | None,
    repository_id: uuid.UUID | None = None,
    actor: Actor,
    reason: str | None = None,
) -> bool:
    """Lift the pause at exactly this scope; ``False`` when there was none; commits.

    A wider pause stays in force: resuming one repository does not resume its workspace.
    """
    rows = _in_force(session, workspace_id, repository_id)
    for row in rows:
        row.resumed_at, row.resumed_by = datetime.now(UTC), actor.ref
        row.resume_reason = reason
        stop = isinstance(row, FactoryStop)
        _audit(session, row, "factory.stop_lifted" if stop else "factory.resumed", actor, reason)
    session.commit()
    return bool(rows)


def _in_force(
    session: Session, workspace_id: uuid.UUID | None, repository_id: uuid.UUID | None
) -> list[FactoryPause | FactoryStop]:
    """The pauses in force at exactly this scope; no ``workspace_id`` is the global stop."""
    if workspace_id is None:
        stops = select(FactoryStop).where(FactoryStop.resumed_at.is_(None))
        return list(session.scalars(stops.with_for_update()))
    pauses = select(FactoryPause).where(
        FactoryPause.workspace_id == workspace_id,
        FactoryPause.repository_connection_id.is_not_distinct_from(repository_id),
        FactoryPause.resumed_at.is_(None),
    )
    return list(session.scalars(pauses.with_for_update()))


def _audit(
    session: Session,
    row: FactoryPause | FactoryStop,
    action: str,
    actor: Actor,
    reason: str | None,
) -> None:
    """One entry in each workspace the pause covers, in the caller's transaction."""
    from scf_api.services.audit import SqlAuditWriter

    stop = isinstance(row, FactoryStop)
    repository_id = None if isinstance(row, FactoryStop) else row.repository_connection_id
    covered = (
        session.scalars(select(Workspace.id)).all()
        if isinstance(row, FactoryStop)
        else [row.workspace_id]
    )
    for workspace_id in covered:
        SqlAuditWriter(session).emit(
            AuditEvent(
                workspace_id=workspace_id,
                action=action,
                actor_id=actor.user_id,
                actor_type="user" if actor.user_id else "system",
                actor_label=actor.ref,
                target_type="repository_connection" if repository_id else "workspace",
                target_id=repository_id or workspace_id,
                severity=(AuditSeverity.CRITICAL if stop else AuditSeverity.WARNING).value,
                reason=reason,
                details={"every_workspace": stop, "cancel_in_flight": row.cancel_in_flight},
            )
        )


def _cancel_runs(
    session: Session,
    workspace_id: uuid.UUID | None,
    connection: RepositoryConnection | None,
    actor: Actor,
) -> Cancelled:
    """Ask the engine to cancel every run the pause covers; each ends at its next checkpoint."""
    from scf_api.services.workflow_engine import select_workflow_engine
    from scf_workflow.temporal.engine import TemporalWorkflowEngine
    from scf_workflow.temporal.payloads import EVENT_CANCEL

    query = (
        select(WorkflowRun.id, WorkflowRun.workspace_id, Task.repo_targets)
        .join(Task, Task.id == WorkflowRun.task_id)
        .where(WorkflowRun.status.in_(_UNFINISHED))
    )
    if workspace_id is not None:
        query = query.where(WorkflowRun.workspace_id == workspace_id)
    names = {connection.name.lower(), connection.repo_id.lower()} if connection else None
    result = Cancelled()
    for run_id, run_workspace, targets in session.execute(query).all():
        if names is not None and not names & {repo.lower() for repo in target_repos(targets)}:
            continue
        engine = select_workflow_engine(session=session, workspace_id=run_workspace)
        try:
            if isinstance(engine, TemporalWorkflowEngine):
                engine.transition(run_id, EVENT_CANCEL, actor=actor.ref, reason=FACTORY_PAUSED)
            else:
                engine.cancel(run_id, actor=actor.ref, reason=FACTORY_PAUSED)
            session.commit()
            result.cancelled.append(run_id)
        except Exception:  # one run the engine cannot reach must not keep the others running
            session.rollback()
            logger.exception("run %s could not be cancelled for a factory pause", run_id)
            result.failed.append(run_id)
    return result


def wake_worker(resumed: list[uuid.UUID]) -> None:  # pragma: no cover - prod seam (broker)
    """Have the worker look at the integration queues now, and start ``resumed``'s issues."""
    from scf_api.enqueue import celery_app
    from scf_api.services.pm_service import enqueue_resume_dispatch

    try:
        celery_app().send_task("scf.integration.sweep_queues")
        for workspace_id in resumed:
            enqueue_resume_dispatch(workspace_id)
    except Exception:  # the row stands, and the sweep runs on its own schedule
        logger.exception("the worker could not be told of a factory pause or resume")


def workspaces_to_wake(session: Session, workspace_id: uuid.UUID | None) -> list[uuid.UUID]:
    """The workspaces whose queued issues a resume may start: one, or all with a tracker."""
    if workspace_id is not None:
        return [workspace_id]
    return list(session.scalars(select(PMConnection.workspace_id).distinct()))


def recent(
    session: Session, workspace_id: uuid.UUID, *, since: datetime | None = None
) -> list[tuple[FactoryPause | FactoryStop, str]]:
    """The pauses covering the workspace that are in force, or ended after ``since``.

    Oldest first, each with what it covers in words.
    """

    def wanted(model: type[FactoryPause] | type[FactoryStop]) -> Any:
        active = model.resumed_at.is_(None)
        return active if since is None else active | (model.resumed_at >= since)

    stops = session.scalars(select(FactoryStop).where(wanted(FactoryStop)))
    pauses = session.execute(
        select(FactoryPause, RepositoryConnection.name)
        .outerjoin(
            RepositoryConnection, RepositoryConnection.id == FactoryPause.repository_connection_id
        )
        .where(FactoryPause.workspace_id == workspace_id, wanted(FactoryPause))
    )
    found: list[tuple[FactoryPause | FactoryStop, str]] = [(s, "every workspace") for s in stops]
    found += [(row, name or "this workspace") for row, name in pauses]
    return sorted(found, key=lambda pair: (pair[0].paused_at, str(pair[0].id)))


__all__ = [
    "FACTORY_PAUSED",
    "Actor",
    "Cancelled",
    "FactoryPaused",
    "OperatorRequired",
    "RepositoryNotFound",
    "pause",
    "recent",
    "refuse_paused",
    "require_sole_workspace",
    "resume",
    "wake_worker",
    "workspaces_to_wake",
]
