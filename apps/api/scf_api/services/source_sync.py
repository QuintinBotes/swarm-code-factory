"""Starting a sync of a source from its id alone: the button's way and the sweep's (#778)."""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from typing import Any, NamedTuple

from sqlalchemy.orm import Session, sessionmaker

from scf_contracts.audit import AuditEvent
from scf_contracts.enums import SyncMode
from scf_db.audit.writer import SqlAuditWriter
from scf_db.models import KnowledgeSource, KnowledgeSyncRun
from scf_db.models.enums import KnowledgeSourceKind, RunStatus
from scf_db.models.enums import SyncMode as DbSyncMode
from scf_knowledge.schedule import open_run
from scf_knowledge.sync import is_tracker_source, resolve_sync_root
from scf_knowledge.web_sources import web_format

#: The worker's ``scf_worker.syncer.sync_source_task``, by name: the API never imports it.
SYNC_SOURCE_TASK = "scf.knowledge.sync_source"
#: The worker's ``scf_worker.tasks.knowledge_refresh.sync_connector_task``, by name too.
SYNC_CONNECTOR_TASK = "scf.knowledge.sync_connector"


class RefreshJob(NamedTuple):
    """The worker's task that reads a source again, without its ``sync_run_id``."""

    task: str
    kwargs: dict[str, Any]


def local_root(source: KnowledgeSource) -> str | None:
    """A local checkout source's root, relative to its workspace's sync directory."""
    root = (source.config or {}).get("root")
    return root if isinstance(root, str) and source.repository_connection_id is None else None


def remember_root(source: KnowledgeSource, root: str, *, prune: bool) -> None:
    """Keep which checkout a repository source was last filled from, for its next refresh."""
    source.config = {**(source.config or {}), "last_sync": {"root": root, "prune": prune}}


def refresh_job(source: KnowledgeSource, sync_root: str | None) -> RefreshJob:
    """What reads ``source`` again; a ``ValueError`` says why nothing can."""
    config = source.config or {}
    source_id = str(source.id)
    if is_tracker_source(source):
        return RefreshJob(SYNC_SOURCE_TASK, {"source_id": source_id})
    if web_format(source) is not None:
        return RefreshJob(SYNC_CONNECTOR_TASK, {"source_id": source_id})
    if source.kind == KnowledgeSourceKind.MCP:
        if config.get("index_status") == "disabled":
            raise ValueError("this connection is not indexed any more")
        return RefreshJob(SYNC_CONNECTOR_TASK, {"source_id": source_id})
    last = config.get("last_sync") or {}
    root = local_root(source) or last.get("root")
    if source.kind != KnowledgeSourceKind.REPO or not isinstance(root, str):
        raise ValueError("this source can't be read again by itself: sync it once first")
    if not sync_root:
        raise ValueError("reading a server path is disabled (SCF_KNOWLEDGE_SYNC_ROOT is unset)")
    path = resolve_sync_root(sync_root, source.workspace_id, root)
    # A missing root would sync as an empty tree and prune the whole index (#563).
    if not os.path.isdir(path):
        raise ValueError("root is missing or not a directory")
    return RefreshJob(
        SYNC_SOURCE_TASK,
        {
            "source_id": source_id,
            "root": path,
            "mode": SyncMode.FULL.value,
            "prune": last.get("prune") is not False,
        },
    )


def start_run(
    factory: sessionmaker[Session],
    source_id: uuid.UUID,
    mode: SyncMode,
    enqueue: Callable[[str], None],
    audit: AuditEvent | None = None,
) -> uuid.UUID:
    """Record a pending run of a source (and ``audit``), then ``enqueue`` it by id.

    Raises ``OpenRunError`` while another one is open, ``LookupError`` for no such source.
    """
    with factory() as session:
        run_id = open_run(session, source_id, DbSyncMode(mode.value)).id
        if audit is not None:
            SqlAuditWriter(session).emit(audit)
        session.commit()
    try:
        enqueue(str(run_id))
    except Exception:
        with factory() as session:
            failed = session.get(KnowledgeSyncRun, run_id)
            if failed is not None:
                failed.status = RunStatus.FAILED
                failed.error = "could not enqueue the run"
                session.commit()
        raise
    return run_id


__all__ = [
    "SYNC_CONNECTOR_TASK",
    "SYNC_SOURCE_TASK",
    "RefreshJob",
    "local_root",
    "refresh_job",
    "remember_root",
    "start_run",
]
