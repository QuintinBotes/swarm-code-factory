"""Re-index a repository's knowledge source when its default branch is pushed (#948)."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts.enums import SyncMode
from scf_db.models import KnowledgeSource, KnowledgeSyncRun, RepositoryConnection
from scf_db.models.enums import KnowledgeSourceKind, RepoProvider, RunStatus

logger = logging.getLogger(__name__)

#: Seconds a push waits before its sync starts; the pushes that follow meanwhile join it.
PUSH_DEBOUNCE_S = 60


def enqueue_pushed_sync(source_id: str, sync_run_id: str) -> None:  # pragma: no cover - prod seam
    """Enqueue the worker's sync of one pushed source (monkeypatched in tests)."""
    from scf_api.services.mcp_index_service import _celery_app

    _celery_app().send_task(
        "scf.knowledge.sync_source",
        args=[source_id],
        kwargs={"pushed": True, "mode": SyncMode.INCREMENTAL.value, "sync_run_id": sync_run_id},
        countdown=PUSH_DEBOUNCE_S,
    )


def sync_pushed_sources(
    factory: sessionmaker[Session],
    provider: RepoProvider,
    *,
    repository_url: object,
    ref: object,
    after: object,
    workspace_id: uuid.UUID | None = None,
) -> None:
    """Start a sync of each source of the pushed repository; never raises.

    The caller has verified the delivery. ``workspace_id`` limits it to the workspace whose
    webhook it is. Only a push to a connection's default branch counts. The waiting run reads
    the branch as it is when it starts, so a push that finds one adds nothing, and neither
    does a repeated delivery of a commit that is already indexed.
    """
    if not (isinstance(repository_url, str) and isinstance(ref, str) and isinstance(after, str)):
        return
    if not after.strip("0"):  # the branch was deleted
        return
    try:
        url = urlsplit(repository_url)
        wanted = select(KnowledgeSource.id).join(
            RepositoryConnection,
            RepositoryConnection.id == KnowledgeSource.repository_connection_id,
        )
        wanted = wanted.where(
            KnowledgeSource.kind == KnowledgeSourceKind.REPO,
            RepositoryConnection.is_active,
            RepositoryConnection.provider == provider,
            func.lower(RepositoryConnection.name) == url.path.strip("/").lower(),
            RepositoryConnection.default_branch == ref.removeprefix("refs/heads/"),
        )
        if provider == RepoProvider.GITHUB:  # a GitLab connection does not store its host
            wanted = wanted.where(func.lower(RepositoryConnection.host) == url.netloc.lower())
        if workspace_id is not None:
            wanted = wanted.where(KnowledgeSource.workspace_id == workspace_id)
        with factory() as session:
            source_ids = session.scalars(wanted).all()
        for source_id in source_ids:
            _sync(factory, source_id, after)
    except Exception:  # the delivery counts all the same; the next push covers this one
        logger.exception("a push did not start a knowledge sync")


def _sync(factory: sessionmaker[Session], source_id: uuid.UUID, after: str) -> None:
    with factory() as session:
        # The row lock serialises concurrent deliveries and syncs, so one run waits per source.
        source = session.get(KnowledgeSource, source_id, with_for_update=True)
        if source is None or source.last_synced_commit == after:
            return
        waiting = select(KnowledgeSyncRun.id).where(
            KnowledgeSyncRun.knowledge_source_id == source_id,
            KnowledgeSyncRun.status == RunStatus.PENDING,
        )
        # shortcut: a waiting sync of a checkout counts too, so its push is only covered by the
        # next one; mark which runs a push started if that gap matters.
        if session.scalar(waiting.limit(1)) is not None:
            return
        run = KnowledgeSyncRun(
            workspace_id=source.workspace_id,
            knowledge_source_id=source_id,
            mode=SyncMode.INCREMENTAL,
            status=RunStatus.PENDING,
            created_at=datetime.now(UTC),
        )
        session.add(run)
        session.commit()
        run_id = run.id
    try:
        enqueue_pushed_sync(str(source_id), str(run_id))
    except Exception:
        with factory() as session:
            failed = session.get(KnowledgeSyncRun, run_id)
            if failed is not None:
                failed.status, failed.error = RunStatus.FAILED, "could not enqueue the run"
                session.commit()
        raise
