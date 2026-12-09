"""Knowledge syncer task (plan Task 1.4 — full + incremental sync, background half).

Drives a knowledge source's full or incremental (git-diff) sync into the hybrid
retrieval store. As with the indexer, the logic is split so it is unit-testable
without Celery or a live database:

* :func:`sync_files` — pure: full-sync an in-memory ``{path: content}`` mapping
  into any :class:`~scf_knowledge.sync.SyncStore` (idempotent by content hash).
* :func:`sync_repo` — pure: full / incremental sync from a checked-out repo root.
* :func:`sync_tracker_source` — a GitHub tracker source (spec J §2.3) through a
  client from :func:`github_tracker_client`: the workspace's GitHub Issues
  connection, never a credential of its own.
* :func:`sync_source_task` — the thin Celery task that builds the default service
  from configuration and delegates to the pure helpers.
* :func:`sweep_abandoned_sync_runs` — on beat, fails the sync runs a dead worker
  left open (#560).
"""

from __future__ import annotations

import re
import subprocess  # nosec B404  # only to read a failed git call's stderr; nothing is run here
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from pydantic import ValidationError
from sqlalchemy import CursorResult, select, update
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts import IndexResult
from scf_contracts import env as scf_env
from scf_contracts.enums import SyncMode
from scf_db.models import KnowledgeSource, KnowledgeSyncRun
from scf_db.models.enums import PMConnectionStatus, PMProvider, RunStatus
from scf_db.session import create_session_factory
from scf_integrations.github import DEFAULT_BASE_URL, GitHubClient, RetryPolicy
from scf_knowledge import KnowledgeService, full_sync, sync_source
from scf_knowledge.sync import (
    PageClient,
    SyncProgress,
    commit_limit,
    is_tracker_source,
    sync_tracker,
    tracker_repo,
)
from scf_worker.beat import SYNC_RUN_SWEEP_TASK
from scf_worker.celery_app import celery_app
from scf_worker.indexer import build_knowledge_service
from scf_worker.reliability import ScfTask

if TYPE_CHECKING:
    from scf_api.services.pm_service import PMConnectionService

__all__ = [
    "ABANDONED",
    "SYNC_RUN_STALE_ENV",
    "TRACKER_NOT_CONNECTED",
    "TrackerNotConnectedError",
    "github_tracker_client",
    "sweep_abandoned_sync_runs",
    "sync_files",
    "sync_repo",
    "sync_source_task",
    "sync_tracker_source",
]

#: Error code of a tracker sync whose workspace has no GitHub Issues connection.
TRACKER_NOT_CONNECTED = "tracker_not_connected"

#: The error of a sync run the sweep ended: it reported no progress within the timeout.
ABANDONED = "abandoned: no progress reported before the staleness timeout"
#: Seconds a pending or running sync run may go without progress (#560).
SYNC_RUN_STALE_ENV = "FORGE_KNOWLEDGE_SYNC_STALE_SECONDS"
#: An absolute path in git's stderr; a ref such as ``origin/main`` is left alone.
_ABSOLUTE_PATH = re.compile(r"(?<![\w.~-])/[^\s'\"]+")

#: Builds the paginated GitHub reader for one tracker source.
TrackerClientFactory = Callable[[KnowledgeSource], PageClient]


class TrackerNotConnectedError(LookupError):
    """No connected GitHub Issues integration covers a tracker source's repository."""

    code = TRACKER_NOT_CONNECTED


def sync_files(
    store: KnowledgeService,
    source_id: str,
    files: Mapping[str, str],
    *,
    prune: bool = True,
) -> IndexResult:
    """Full-sync an in-memory ``{path: content}`` mapping into ``store``."""
    return full_sync(store, source_id, files, prune=prune)


def sync_repo(
    store: KnowledgeService,
    source_id: str,
    root: str,
    *,
    mode: SyncMode = SyncMode.FULL,
    base_ref: str | None = None,
    head_ref: str | None = None,
    prune: bool = True,
    max_commits: int | None = None,
    progress: SyncProgress | None = None,
) -> IndexResult:
    """Full / incremental (git-diff) sync from a checked-out repository ``root``."""
    return sync_source(
        store,
        source_id,
        root,
        mode=mode,
        base_ref=base_ref,
        head_ref=head_ref,
        prune=prune,
        max_commits=max_commits,
        progress=progress,
    )


def github_tracker_client(
    source: KnowledgeSource, connections: PMConnectionService
) -> GitHubClient:
    """A :class:`GitHubClient` for ``source``'s repository from the workspace's connection.

    Built as the GitHub Issues adapter builds its client: the connection's
    base URL (default ``api.github.com``), ``RetryPolicy()``, and the
    connection's vault credential as the bearer token, read through
    ``PMConnectionService``'s own lookup (no credential of its own). Raises
    :class:`TrackerNotConnectedError` when no enabled GitHub Issues
    connection with a credential covers the repository.
    """
    repo = tracker_repo(source.uri).lower()
    for connection in connections.list(source.workspace_id):
        if (
            connection.provider != PMProvider.GITHUB_ISSUES
            or connection.status == PMConnectionStatus.DISABLED
            or GitHubClient.owner_repo(connection.external_project_key).lower() != repo
        ):
            continue
        header = connections._auth_header(connection)  # the adapter's "Bearer <secret>"
        if header and header.startswith("Bearer "):
            return GitHubClient(
                token=header.removeprefix("Bearer "),
                base_url=connection.external_base_url or DEFAULT_BASE_URL,
                retry=RetryPolicy(),
            )
    raise TrackerNotConnectedError(
        f"{TRACKER_NOT_CONNECTED}: no connected GitHub Issues integration for {repo}"
    )


def sync_tracker_source(
    store: KnowledgeService, source: KnowledgeSource, client_factory: TrackerClientFactory
) -> IndexResult:
    """Full sync of a GitHub tracker source through a client from ``client_factory``."""
    client = client_factory(source)
    try:
        return sync_tracker(store, source, client)
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            close()


def _github_tracker_client(source: KnowledgeSource) -> GitHubClient:  # pragma: no cover
    """Production seam: the PM connection service the GitHub Issues dispatch path uses."""
    from scf_worker.tasks.pm_dispatch import _connection_service, _session_factory

    return github_tracker_client(source, _connection_service(_session_factory()))


def _load_source(store: KnowledgeService, source_id: str) -> KnowledgeSource | None:
    with store.session_factory() as session:
        return session.get(KnowledgeSource, uuid.UUID(source_id))


def _record_sync(store: KnowledgeService, source_id: str) -> None:
    """Stamp ``last_synced_at`` after a successful sync (the knowledge page's freshness)."""
    with store.session_factory() as session:
        source = session.get(KnowledgeSource, uuid.UUID(source_id))
        if source is not None:
            source.last_synced_at = datetime.now(UTC)
            session.commit()


def _update_run(store: KnowledgeService, run_id: str | None, **fields: Any) -> None:
    """Set ``fields`` on the sync run the API enqueued (none: nothing to report)."""
    if run_id is None:
        return
    with store.session_factory() as session:
        run = session.get(KnowledgeSyncRun, uuid.UUID(run_id))
        if run is not None:
            for name, value in fields.items():
                setattr(run, name, value)
            session.commit()


def _start_run(store: KnowledgeService, run_id: str | None) -> uuid.UUID | None:
    """Mark the run running, or fail it while another run of its source runs; that run's id."""
    if run_id is None:
        return None
    now = datetime.now(UTC)
    with store.session_factory() as session:
        run = session.get(KnowledgeSyncRun, uuid.UUID(run_id))
        if run is None:
            return None
        # The source row lock serialises two workers starting runs of one source.
        session.execute(
            select(KnowledgeSource.id)
            .where(KnowledgeSource.id == run.knowledge_source_id)
            .with_for_update()
        )
        other = session.scalars(
            select(KnowledgeSyncRun.id).where(
                KnowledgeSyncRun.knowledge_source_id == run.knowledge_source_id,
                KnowledgeSyncRun.status == RunStatus.RUNNING,
                KnowledgeSyncRun.id != run.id,
            )
        ).first()
        if other is None:
            run.status, run.started_at = RunStatus.RUNNING, now
        else:
            run.status, run.finished_at = RunStatus.FAILED, now
            run.error = f"sync run {other} of this source is already running"
        session.commit()
    return other


def _failure(exc: Exception) -> str:
    """A failed run's error: its cause, without server paths or file contents (#569)."""
    if isinstance(exc, subprocess.CalledProcessError):
        lines = [line.strip() for line in str(exc.stderr or "").splitlines() if line.strip()]
        if not lines:
            return f"git exited with status {exc.returncode}"
        return "git failed: " + _ABSOLUTE_PATH.sub("<path>", lines[0])[:300]
    # A ValueError is the caller's input (a bad ref) or a fixed policy message; a
    # ValidationError quotes the values it refused, and others may name server paths.
    if isinstance(exc, ValueError) and not isinstance(exc, ValidationError):
        return str(exc)
    return type(exc).__name__


def _counts(result: IndexResult) -> dict[str, int]:
    return {
        "chunks_indexed": result.indexed,
        "chunks_skipped": result.skipped,
        "chunks_deleted": result.deleted,
    }


#: The tracker client factory the task uses (tests swap in a fake).
tracker_client_factory: TrackerClientFactory = _github_tracker_client


@celery_app.task(bind=True, base=ScfTask, name="forge.knowledge.sync_source")
def sync_source_task(
    self: ScfTask,
    source_id: str,
    *,
    files: dict[str, str] | None = None,
    root: str | None = None,
    mode: str = SyncMode.FULL.value,
    base_ref: str | None = None,
    head_ref: str | None = None,
    prune: bool = True,
    idempotency_key: str | None = None,
    sync_run_id: str | None = None,
) -> dict[str, Any]:
    """Celery entrypoint: full / incremental sync for ``source_id``.

    Provide either ``files`` (full sync of inline content) or ``root`` (sync a
    checked-out tree; incremental requires ``base_ref``; commit history only
    when the source's ``config.commits`` enables it). A GitHub tracker source
    needs neither: it syncs through the workspace's GitHub Issues connection
    (``POST /knowledge/sync`` enqueues it). The optional ``idempotency_key``
    collapses a re-delivered enqueue to a single run. ``sync_run_id`` is the
    run ``POST /knowledge/sync`` recorded: it is marked running, its counts move
    after every written batch, and it ends succeeded or failed.
    """
    if self.is_duplicate(idempotency_key):
        return {"deduplicated": True, "idempotency_key": idempotency_key}
    service = build_knowledge_service()
    if (running := _start_run(service, sync_run_id)) is not None:
        return {"refused": True, "running_sync_run_id": str(running)}
    try:
        result = _sync(
            service, source_id, files, root, SyncMode(mode), base_ref, head_ref, prune, sync_run_id
        )
    except Exception as exc:
        now = datetime.now(UTC)
        _update_run(
            service, sync_run_id, status=RunStatus.FAILED, error=_failure(exc), finished_at=now
        )
        raise
    _update_run(
        service,
        sync_run_id,
        status=RunStatus.FAILED if result.errors else RunStatus.SUCCEEDED,
        error="; ".join(result.errors[:5]) or None,
        resources_skipped=sum(result.files_skipped.values()),
        finished_at=datetime.now(UTC),
        **_counts(result),
    )
    return result.model_dump()


def _sync(
    service: KnowledgeService,
    source_id: str,
    files: dict[str, str] | None,
    root: str | None,
    sync_mode: SyncMode,
    base_ref: str | None,
    head_ref: str | None,
    prune: bool,
    sync_run_id: str | None,
) -> IndexResult:
    if files is not None:
        result = sync_files(service, source_id, files, prune=prune)
    elif root is not None:
        source = _load_source(service, source_id)
        result = sync_repo(
            service,
            source_id,
            root,
            mode=sync_mode,
            base_ref=base_ref,
            head_ref=head_ref,
            prune=prune,
            max_commits=commit_limit(source.config) if source is not None else None,
            progress=lambda done, totals: _update_run(
                service, sync_run_id, resources_seen=done, **_counts(totals)
            ),
        )
    elif (source := _load_source(service, source_id)) is not None and is_tracker_source(source):
        result = sync_tracker_source(service, source, tracker_client_factory)
    else:
        raise ValueError("sync_source_task requires either 'files' or 'root'")
    if not result.errors:  # a sync that raised or reported errors is not fresh
        _record_sync(service, source_id)
    return result


def sweep_abandoned_sync_runs(
    session_factory: sessionmaker[Session] | None = None, *, now: datetime | None = None
) -> int:
    """Fail pending or running sync runs with no progress past the timeout; how many.

    Every progress report moves a run's ``updated_at``, so its age is the signal.
    """
    now = now or datetime.now(UTC)
    stale_before = now - timedelta(seconds=float(scf_env.getenv(SYNC_RUN_STALE_ENV, "3600")))
    with (session_factory or create_session_factory())() as session:
        result = session.execute(
            update(KnowledgeSyncRun)
            .where(
                KnowledgeSyncRun.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
                KnowledgeSyncRun.updated_at < stale_before,
            )
            .values(status=RunStatus.FAILED, error=ABANDONED, finished_at=now)
        )
        session.commit()
    return int(cast("CursorResult[Any]", result).rowcount or 0)


@celery_app.task(name=SYNC_RUN_SWEEP_TASK)
def sweep_abandoned_sync_runs_task() -> int:
    """Beat entrypoint: one sweep over abandoned sync runs."""
    return sweep_abandoned_sync_runs()
