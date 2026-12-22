"""Delete a workspace with everything it owns; its audit record stays (#949).

``POST /workspace/deletion`` queues ``scf.workspace.delete`` once an admin has typed the
workspace's name. The rows go in one transaction, which commits only after the files are
gone: a deletion that fails leaves the workspace listed, to be deleted again. When the
worker dies, the broker delivers the task again and it starts over. Inserts into the
workspace wait meanwhile, so it keeps to the ordinary task limit; one that fails or needs
longer changes nothing, and says so in the audit log.

Other workers may keep copies on disks of their own (in Helm, each worker pod has its own
mirrors and dependency caches), so every worker process sweeps its disk as well.
"""

from __future__ import annotations

import logging
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import worker_ready
from sqlalchemy import delete, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from scf_agent.sandbox import SandboxSettings
from scf_api.services.workspace_deletion import DELETE_TASK, unfinished_work
from scf_api.settings import get_settings
from scf_contracts.audit import AuditEvent, AuditSeverity
from scf_db.audit.writer import SqlAuditWriter
from scf_db.base import AUDIT_TABLES, allow_erasing
from scf_db.models import AuditLog, Workspace
from scf_db.session import create_session_factory
from scf_db.workspace_tables import owned_by, owned_tables
from scf_worker.celery_app import RELIABILITY, celery_app
from scf_worker.dispatch import mirrors_dir
from scf_worker.syncer import knowledge_sync_root

__all__ = [
    "DeletionRunningError",
    "OutOfTimeError",
    "delete_workspace",
    "delete_workspace_task",
    "start_sweeping",
    "sweep_deleted",
    "workspace_dirs",
]

logger = logging.getLogger("scf.workspace_deletion")

RETRY_SECONDS = 600
SWEEP_SECONDS = 3600
DELETED = "workspace.deleted"
FAILED = "workspace.deletion_failed"


def _parents() -> list[Path]:
    """The places SCF keeps files, each with one directory per workspace, named by its id."""
    parents = [Path(get_settings().spec_root), mirrors_dir()]
    if sync_root := knowledge_sync_root():
        parents.append(Path(sync_root))
    if worktree_root := SandboxSettings.from_env().worktree_root:
        parents.append(Path(worktree_root) / "deps-cache")
    return parents


def workspace_dirs(workspace_id: uuid.UUID) -> list[Path]:
    """The workspace's own directory in each place SCF keeps files."""
    return [parent / str(workspace_id) for parent in _parents()]


def sweep_deleted(factory: sessionmaker[Session], parents: list[Path]) -> list[Path]:
    """Remove this disk's directories of workspaces that were deleted; the ones removed.

    Only on proof: the audit log records the deletion, and the workspace is not there. An
    empty or another deployment's database has no such record, so nothing goes.
    """
    found: dict[uuid.UUID, list[Path]] = {}
    for parent in parents:
        for path in parent.iterdir() if parent.is_dir() else ():
            try:
                workspace_id = uuid.UUID(path.name)
            except ValueError:
                continue
            if str(workspace_id) == path.name:
                found.setdefault(workspace_id, []).append(path)
    if not found:
        return []
    with factory() as session:
        deleted = session.scalars(
            select(AuditLog.workspace_id)
            .where(
                AuditLog.workspace_id.in_(found),
                AuditLog.action == DELETED,
                ~select(Workspace.id).where(Workspace.id == AuditLog.workspace_id).exists(),
            )
            .distinct()
        ).all()
    removed = []
    for workspace_id in deleted:
        for path in found[workspace_id]:
            try:
                _remove(path, workspace_id)
            except OSError:  # a read-only mount, or in use: the next sweep tries again
                logger.warning("%s of a deleted workspace was not removed", path, exc_info=True)
            else:
                removed.append(path)
    return removed


def start_sweeping(**_kwargs: object) -> None:
    """Sweep this worker's disk now and every hour, on a thread of its own."""

    def sweep() -> None:
        while True:
            try:
                if removed := sweep_deleted(create_session_factory(), _parents()):
                    logger.warning("removed %d directories of deleted workspaces", len(removed))
            except Exception:  # such as a database that is away: the next sweep tries again
                logger.exception("the directories of deleted workspaces were not swept")
            time.sleep(SWEEP_SECONDS)

    threading.Thread(target=sweep, name="scf-deleted-workspaces", daemon=True).start()


worker_ready.connect(start_sweeping, weak=False)


class DeletionRunningError(Exception):
    """Another task is deleting this workspace; nothing was changed."""


class OutOfTimeError(Exception):
    """The deletion needs more time than it has; nothing was changed."""


def delete_workspace(
    factory: sessionmaker[Session],
    workspace_id: uuid.UUID,
    dirs: list[Path],
    *,
    seconds: float,
    actor_id: uuid.UUID | None = None,
    actor_label: str | None = None,
) -> dict[str, int] | None:
    """Delete it and return the rows deleted per table; ``None`` when nothing was deleted."""

    def audit(session: Session, action: str, result: str, details: dict[str, Any]) -> None:
        SqlAuditWriter(session).emit(
            AuditEvent(
                workspace_id=workspace_id,
                action=action,
                actor_id=actor_id,
                actor_label=actor_label,
                target_type="workspace",
                target_id=workspace_id,
                result=result,
                severity=AuditSeverity.CRITICAL.value,
                details=details,
            )
        )

    try:
        return _delete(factory, workspace_id, dirs, time.monotonic() + seconds, audit)
    except DeletionRunningError:
        raise
    except Exception as exc:
        late = isinstance(exc, OutOfTimeError | SoftTimeLimitExceeded) or (
            isinstance(exc, OperationalError)
            and getattr(exc.orig, "sqlstate", None) == "57014"  # query_canceled
        )
        reason = (
            f"It needs more than the {seconds:.0f} seconds it has. Raise SCF_TASK_SOFT_TIME_LIMIT"
            " and SCF_TASK_TIME_LIMIT on the worker, then ask for the deletion again."
            if late
            else "It failed, see the worker's log. Ask for the deletion again."
        )
        with factory() as session:  # the workspace is still there, and so is its audit page
            audit(session, FAILED, "failure", {"reason": reason, "error": type(exc).__name__})
            session.commit()
        raise


def _delete(
    factory: sessionmaker[Session],
    workspace_id: uuid.UUID,
    dirs: list[Path],
    deadline: float,
    audit: Callable[[Session, str, str, dict[str, Any]], None],
) -> dict[str, int] | None:
    with factory() as session:

        def limit() -> None:
            """Have Postgres end the next statement in time: it outlives a killed worker."""
            left = int((deadline - time.monotonic()) * 1000)
            if left <= 0:
                raise OutOfTimeError
            session.execute(select(func.set_config("statement_timeout", str(left), True)))

        # Not the row's lock: an ordinary insert into the workspace holds that for a moment.
        key = func.hashtextextended(f"{DELETE_TASK}:{workspace_id}", 0)
        if not session.scalar(select(func.pg_try_advisory_xact_lock(key))):
            raise DeletionRunningError(workspace_id)
        limit()
        # The lock also holds back every insert that refers to the workspace.
        found = session.scalar(
            select(Workspace.id).where(Workspace.id == workspace_id).with_for_update()
        )
        if found is None:
            return None  # delivered twice: it is gone already

        if work := unfinished_work(session, workspace_id):  # started since the request
            audit(session, "workspace.deletion_refused", "denied", {"unfinished": work})
            session.commit()
            logger.error("workspace %s was not deleted: %s is unfinished", workspace_id, work)
            return None

        allow_erasing(session, workspace_id)
        tables = [table for table in owned_tables() if table.name not in AUDIT_TABLES]
        # Counted first: deleting a row also deletes the rows that refer to it.
        counts: dict[str, int] = {}
        for table in tables:
            limit()
            owned = select(func.count()).select_from(table).where(owned_by(table, workspace_id))
            if count := session.scalar(owned):
                counts[table.name] = count
        for table in reversed(tables):
            limit()
            session.connection().execute(delete(table).where(owned_by(table, workspace_id)))
        limit()
        session.connection().execute(delete(Workspace).where(Workspace.id == workspace_id))
        audit(session, DELETED, "success", {"rows": counts})
        session.flush()
        for path in dirs:
            _remove(path, workspace_id)
        session.commit()
    logger.warning("workspace %s was deleted: %d rows", workspace_id, sum(counts.values()))
    return counts


def _remove(path: Path, workspace_id: uuid.UUID) -> None:
    """Remove one directory named after the workspace, and never what a link points to."""
    if path.name != str(workspace_id):
        raise ValueError(f"{path} is not a directory of workspace {workspace_id}")
    if path.is_symlink():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


@celery_app.task(name=DELETE_TASK, bind=True, max_retries=None)  # as long as another one runs
def delete_workspace_task(
    self: Any, workspace_id: str, actor_id: str | None = None, actor_label: str | None = None
) -> dict[str, int] | None:
    """Celery entrypoint; run again after a failure, it finishes the deletion."""
    ws = uuid.UUID(workspace_id)
    try:
        return delete_workspace(
            create_session_factory(),
            ws,
            workspace_dirs(ws),
            seconds=RELIABILITY.task_soft_time_limit * 0.8,  # the rest is for the files
            actor_id=uuid.UUID(actor_id) if actor_id else None,
            actor_label=actor_label,
        )
    except DeletionRunningError as exc:
        # Look again later: the other one may be a lost worker's, about to roll back.
        raise self.retry(exc=exc, countdown=RETRY_SECONDS) from exc
