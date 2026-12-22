"""Delete a workspace with everything it owns; its audit record stays (#949).

``POST /workspace/deletion`` queues ``scf.workspace.delete`` once an admin has typed the
workspace's name. The rows go in one transaction, which commits only after the files are
gone: a deletion that fails leaves the workspace listed, to be deleted again.
"""

from __future__ import annotations

import logging
import shutil
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from scf_agent.sandbox import SandboxSettings
from scf_api.services.workspace_deletion import DELETE_TASK, unfinished_work
from scf_api.settings import get_settings
from scf_contracts.audit import AuditEvent, AuditSeverity
from scf_db.audit.writer import SqlAuditWriter
from scf_db.base import AUDIT_TABLES, allow_erasing
from scf_db.models import Workspace
from scf_db.session import create_session_factory
from scf_db.workspace_tables import owned_by, owned_tables
from scf_worker.celery_app import celery_app
from scf_worker.dispatch import mirrors_dir
from scf_worker.syncer import knowledge_sync_root

__all__ = ["delete_workspace", "delete_workspace_task", "workspace_dirs"]

logger = logging.getLogger("scf.workspace_deletion")

#: A large index takes a while; the workspace is locked meanwhile, no other one is.
TIME_LIMIT = 4 * 3600


def workspace_dirs(workspace_id: uuid.UUID) -> list[Path]:
    """The workspace's own directory in each place SCF keeps files."""
    name = str(workspace_id)
    parents = [Path(get_settings().spec_root), mirrors_dir()]
    if sync_root := knowledge_sync_root():
        parents.append(Path(sync_root))
    if worktree_root := SandboxSettings.from_env().worktree_root:
        parents.append(Path(worktree_root) / "deps-cache")
    return [parent / name for parent in parents]


def delete_workspace(
    factory: sessionmaker[Session],
    workspace_id: uuid.UUID,
    dirs: list[Path],
    *,
    actor_id: uuid.UUID | None = None,
    actor_label: str | None = None,
) -> dict[str, int] | None:
    """Delete it and return the rows deleted per table; ``None`` when nothing was deleted."""
    with factory() as session:
        # The lock also holds back every insert that refers to the workspace.
        found = session.scalar(
            select(Workspace.id).where(Workspace.id == workspace_id).with_for_update()
        )
        if found is None:
            return None  # delivered twice: it is gone already

        def audit(action: str, result: str, details: dict[str, Any]) -> None:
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

        if work := unfinished_work(session, workspace_id):  # started since the request
            audit("workspace.deletion_refused", "denied", {"unfinished": work})
            session.commit()
            logger.error("workspace %s was not deleted: %s is unfinished", workspace_id, work)
            return None

        allow_erasing(session, workspace_id)
        tables = [table for table in owned_tables() if table.name not in AUDIT_TABLES]
        # Counted first: deleting a row also deletes the rows that refer to it.
        counts = {
            table.name: count
            for table in tables
            if (
                count := session.scalar(
                    select(func.count()).select_from(table).where(owned_by(table, workspace_id))
                )
            )
        }
        for table in reversed(tables):
            session.connection().execute(delete(table).where(owned_by(table, workspace_id)))
        session.connection().execute(delete(Workspace).where(Workspace.id == workspace_id))
        audit("workspace.deleted", "success", {"rows": counts})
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


@celery_app.task(name=DELETE_TASK, soft_time_limit=TIME_LIMIT, time_limit=TIME_LIMIT + 60)
def delete_workspace_task(
    workspace_id: str, actor_id: str | None = None, actor_label: str | None = None
) -> dict[str, int] | None:
    """Celery entrypoint; run again after a failure, it finishes the deletion."""
    ws = uuid.UUID(workspace_id)
    return delete_workspace(
        create_session_factory(),
        ws,
        workspace_dirs(ws),
        actor_id=uuid.UUID(actor_id) if actor_id else None,
        actor_label=actor_label,
    )
