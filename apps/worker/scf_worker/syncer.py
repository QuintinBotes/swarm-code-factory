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
* :func:`delete_source_task` — deletes a source and its chunks (#673).
* :func:`sweep_abandoned_sync_runs` — on beat, fails the sync runs a dead worker
  left open (#560).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import signal
import subprocess  # nosec B404  # only to read a failed git call's stderr; nothing is run here
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import httpx
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import worker_shutting_down
from celery.worker.state import active_requests
from pydantic import ValidationError
from sqlalchemy import CursorResult, select, update
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts import IndexResult
from scf_contracts import env as scf_env
from scf_contracts.enums import SyncMode
from scf_db.models import KnowledgeSource, KnowledgeSyncRun, RepositoryConnection
from scf_db.models.enums import PMConnectionStatus, PMProvider, RunStatus
from scf_db.session import create_session_factory
from scf_integrations.errors import GitHubError
from scf_integrations.github import DEFAULT_BASE_URL, GitHubClient, RetryPolicy
from scf_knowledge import KnowledgeService, full_sync, sync_source
from scf_knowledge.interrupts import SyncStopped
from scf_knowledge.schedule import settle
from scf_knowledge.sync import (
    PageClient,
    SyncProgress,
    commit_limit,
    is_tracker_source,
    resolve_sync_root,
    sync_tracker,
    tracker_repo,
)
from scf_worker import finalizer
from scf_worker.beat import SYNC_RUN_SWEEP_TASK
from scf_worker.celery_app import celery_app
from scf_worker.indexer import build_knowledge_service
from scf_worker.reliability import ScfTask, _env_int

if TYPE_CHECKING:
    from scf_api.services.pm_service import PMConnectionService

__all__ = [
    "ABANDONED",
    "STOPPED",
    "SYNC_RUN_STALE_ENV",
    "SYNC_TIME_LIMIT_ENV",
    "TRACKER_NOT_CONNECTED",
    "TrackerNotConnectedError",
    "delete_source_task",
    "github_tracker_client",
    "sweep_abandoned_sync_runs",
    "sync_files",
    "sync_repo",
    "sync_source_task",
    "sync_tracker_source",
    "workspace_tracker_client",
]

#: Error code of a tracker sync whose workspace has no GitHub Issues connection.
TRACKER_NOT_CONNECTED = "tracker_not_connected"

#: The error of a sync run the sweep ended: it reported no progress within the timeout.
ABANDONED = "abandoned: no progress reported before the staleness timeout"
#: The error of a run whose worker was told to stop, by a restart or a deploy (#833).
STOPPED = "abandoned: the worker was stopped"
#: Seconds a pending or running sync run may go without progress (#560).
SYNC_RUN_STALE_ENV = "SCF_KNOWLEDGE_SYNC_STALE_SECONDS"
#: Seconds a sync task runs before its soft time limit; the hard limit is 300 s later (#585).
SYNC_TIME_LIMIT_ENV = "SCF_KNOWLEDGE_SYNC_TIME_LIMIT"
SYNC_TIME_LIMIT = _env_int(SYNC_TIME_LIMIT_ENV, 3600)
#: An absolute path in git's stderr; a ref such as ``origin/main`` is left alone.
_ABSOLUTE_PATH = re.compile(r"(?<![\w.~-])/[^\s'\"]+")

#: Builds the paginated GitHub reader for one tracker source.
TrackerClientFactory = Callable[[KnowledgeSource], PageClient]

logger = logging.getLogger(__name__)


class TrackerNotConnectedError(LookupError):
    """No connected GitHub Issues integration covers a tracker source's repository."""

    code = TRACKER_NOT_CONNECTED


class _WorkerStopping(SyncStopped):
    """Raised in a sync or deletion whose worker was told to stop."""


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


def workspace_tracker_client(
    source: KnowledgeSource,
    connections: PMConnectionService,
    session_factory: sessionmaker[Session],
    *,
    transport: httpx.BaseTransport | None = None,
) -> GitHubClient:
    """:func:`github_tracker_client`, else the GitHub App of the source's repository (#757).

    The App reads only while the repository the source was made for is an active
    connection, with a token for that repository that can read its issues and pull
    requests and nothing else.
    """
    try:
        return github_tracker_client(source, connections)
    except TrackerNotConnectedError:
        repo = tracker_repo(source.uri)
        with session_factory() as session:
            connection = session.get(RepositoryConnection, source.repository_connection_id)
            if connection is None or not connection.is_active:
                raise
        credentials = finalizer.workspace_credentials(
            source.workspace_id, repo, session_factory=session_factory
        )
        if credentials is None:
            raise
    token = finalizer.mint_token(
        credentials,
        repo,
        {"issues": "read", "pull_requests": "read"},
        workspace_id=source.workspace_id,
        session_factory=session_factory,
        transport=transport,
    )
    return GitHubClient(
        token=token, base_url=credentials.api_base_url, retry=RetryPolicy(), transport=transport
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

    factory = _session_factory()
    return workspace_tracker_client(source, _connection_service(factory), factory)


def knowledge_sync_root() -> str | None:
    """The configured base of the checkouts a sync may read (tests swap in their own)."""
    from scf_api.settings import get_settings

    return get_settings().knowledge_sync_root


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


def _settle(store: KnowledgeService, source_id: str, *, ok: bool) -> None:
    """Note how a sync ended, which sets when the source is next read (#778)."""
    with store.session_factory() as session:
        source = session.get(KnowledgeSource, uuid.UUID(source_id), with_for_update=True)
        if source is not None:
            settle(source, ok=ok, now=datetime.now(UTC))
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


def _start_run(store: KnowledgeService, run_id: str | None) -> dict[str, Any] | None:
    """Mark a pending run running; the task's refusal when it may not run.

    It is refused when the run is no longer pending (a redelivered task must not
    reopen a run the sweep or another worker ended, #585) and, failing the run,
    while another run of its source runs.
    """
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
        session.refresh(run)  # its status as of the lock, not of the first read
        if run.status != RunStatus.PENDING:
            return {"refused": True, "sync_run_status": run.status.value}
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
    return None if other is None else {"refused": True, "running_sync_run_id": str(other)}


def _raised(kind: type[Exception], exc: BaseException | None) -> bool:
    """``exc`` is a ``kind``, also when an error raised while unwinding masks it."""
    while exc is not None:
        if isinstance(exc, kind):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _fail_run(store: KnowledgeService, run_id: str | None, exc: Exception) -> None:
    """Mark the run failed with ``exc``'s cause, on a fresh connection if needed (#585)."""
    if run_id is None:
        return
    for attempt in range(2):
        try:
            with store.session_factory() as session:
                run = session.get(KnowledgeSyncRun, uuid.UUID(run_id))
                if run is not None:
                    run.status, run.finished_at = RunStatus.FAILED, datetime.now(UTC)
                    run.error = (
                        f"time limit exceeded after {run.resources_seen} files"
                        if _raised(SoftTimeLimitExceeded, exc)
                        else STOPPED
                        if _raised(_WorkerStopping, exc)
                        else _failure(exc)
                    )
                    session.commit()
            return
        except Exception:
            if attempt:
                logger.exception("could not record the failure of sync run %s", run_id)
                return
            # A query the time limit interrupted can leave its pooled connection mid-command;
            # drop the pool so the retry opens a fresh connection.
            cast("sessionmaker[Session]", store.session_factory).kw["bind"].dispose()


def _failure(exc: Exception) -> str:
    """A failed run's error: its cause, without server paths or file contents (#569)."""
    if isinstance(exc, subprocess.CalledProcessError):
        lines = [line.strip() for line in str(exc.stderr or "").splitlines() if line.strip()]
        if not lines:
            return f"git exited with status {exc.returncode}"
        return "git failed: " + _ABSOLUTE_PATH.sub("<path>", lines[0])[:300]
    # A ValueError is the caller's input (a bad ref) or a fixed policy message; a
    # ValidationError quotes the values it refused, and others may name server paths.
    # The reason GitHub cannot be read names a repository and what GitHub answered (#757).
    if isinstance(exc, TrackerNotConnectedError | GitHubError):
        return str(exc)
    if isinstance(exc, ValueError) and not isinstance(exc, ValidationError):
        return str(exc)
    return type(exc).__name__


def _counts(result: IndexResult) -> dict[str, int]:
    return {
        "chunks_indexed": result.indexed,
        "chunks_skipped": result.skipped,
        "chunks_deleted": result.deleted,
    }


def _stop(signum: int, frame: object) -> None:
    raise _WorkerStopping


#: The tracker client factory the task uses (tests swap in a fake).
tracker_client_factory: TrackerClientFactory = _github_tracker_client


@celery_app.task(
    bind=True,
    base=ScfTask,
    name="scf.knowledge.sync_source",
    soft_time_limit=SYNC_TIME_LIMIT,
    time_limit=SYNC_TIME_LIMIT + 300,
    throws=(ValueError,),  # a bad ref or a refused policy: logged without a traceback
)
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
    after every written batch, and it ends succeeded or failed (also on the time
    limit, :data:`SYNC_TIME_LIMIT_ENV`). A run that is no longer pending is refused.
    """
    if self.is_duplicate(idempotency_key):
        return {"deduplicated": True, "idempotency_key": idempotency_key}
    service = build_knowledge_service()
    if (refusal := _start_run(service, sync_run_id)) is not None:
        return refusal
    previous = signal.signal(signal.SIGUSR2, _stop)
    try:
        result = _sync(
            service, source_id, files, root, SyncMode(mode), base_ref, head_ref, prune, sync_run_id
        )
        _update_run(
            service,
            sync_run_id,
            status=RunStatus.FAILED if result.errors else RunStatus.SUCCEEDED,
            error="; ".join(result.errors[:5]) or None,
            resources_skipped=sum(result.files_skipped.values()),
            files_skipped=result.files_skipped,
            files_skipped_sample=result.files_skipped_sample,
            finished_at=datetime.now(UTC),
            **_counts(result),
        )
        _settle(service, source_id, ok=not result.errors)
    except Exception as exc:  # the soft time limit too: no exception leaves the run running
        _fail_run(service, sync_run_id, exc)
        if not _raised(_WorkerStopping, exc):  # a restart is not the source's failure
            with contextlib.suppress(Exception):  # the run's error is what matters
                _settle(service, source_id, ok=False)
        raise
    finally:
        signal.signal(signal.SIGUSR2, previous)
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
        if source is None:
            raise ValueError("the knowledge source no longer exists")
        sync_root = knowledge_sync_root()
        if not sync_root:
            raise ValueError("the worker has no knowledge sync root (SCF_KNOWLEDGE_SYNC_ROOT)")
        # Resolved again just before the walk: a link swapped in since the API's check is refused.
        root = resolve_sync_root(sync_root, source.workspace_id, root)
        result = sync_repo(
            service,
            source_id,
            root,
            mode=sync_mode,
            base_ref=base_ref,
            head_ref=head_ref,
            prune=prune,
            max_commits=commit_limit(source.config),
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


@celery_app.task(
    bind=True,
    base=ScfTask,
    name="knowledge.delete_source",
    soft_time_limit=SYNC_TIME_LIMIT,
    time_limit=SYNC_TIME_LIMIT + 300,
)
def delete_source_task(self: ScfTask, source_id: str, *, sync_run_id: str) -> dict[str, Any]:
    """Celery entrypoint: delete ``source_id`` and its chunks (``DELETE /knowledge/sources/{id}``).

    ``sync_run_id`` is the run the API recorded: while it is open no sync of the
    source starts, and it goes with the source. A failed deletion fails the run,
    leaving the source with its remaining chunks, to be deleted again.
    """
    service = build_knowledge_service()
    if (refusal := _start_run(service, sync_run_id)) is not None:
        return refusal
    previous = signal.signal(signal.SIGUSR2, _stop)
    try:
        deleted = service.delete_source(
            source_id,
            progress=lambda done: _update_run(service, sync_run_id, chunks_deleted=done),
        )
    except Exception as exc:
        _fail_run(service, sync_run_id, exc)
        raise
    finally:
        signal.signal(signal.SIGUSR2, previous)
    return {"source_id": source_id, "chunks_deleted": deleted}


@worker_shutting_down.connect
def _stop_syncs(**_kwargs: object) -> None:
    """End the running syncs and deletions of a worker that is told to stop (#833).

    Celery waits for them, but they outlast a container's grace period: killed with the
    worker, they would leave their runs open and their sources refused until the sweep.
    """
    for request in list(active_requests):
        if request.name in (sync_source_task.name, delete_source_task.name):
            with contextlib.suppress(ProcessLookupError):
                os.kill(request.worker_pid, signal.SIGUSR2)


def sweep_abandoned_sync_runs(
    session_factory: sessionmaker[Session] | None = None, *, now: datetime | None = None
) -> int:
    """Fail pending or running sync runs with no progress past the timeout; how many.

    Every progress report moves a run's ``updated_at``, so its age is the signal.
    """
    now = now or datetime.now(UTC)
    stale_before = now - timedelta(seconds=float(scf_env.getenv(SYNC_RUN_STALE_ENV, "3600")))
    stale = (
        KnowledgeSyncRun.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
        KnowledgeSyncRun.updated_at < stale_before,
    )
    failed = 0
    with (session_factory or create_session_factory())() as session:
        found = select(KnowledgeSyncRun.knowledge_source_id).where(*stale).distinct()
        for source_id in session.scalars(found).all():
            # The source first, then its runs: the order in which a run is opened.
            source = session.get(KnowledgeSource, source_id, with_for_update=True)
            result = session.execute(
                update(KnowledgeSyncRun)
                .where(KnowledgeSyncRun.knowledge_source_id == source_id, *stale)
                .values(status=RunStatus.FAILED, error=ABANDONED, finished_at=now)
            )
            count = int(cast("CursorResult[Any]", result).rowcount or 0)
            if source is not None and count:  # its worker could not note that it failed
                settle(source, ok=False, now=now)
            session.commit()
            failed += count
    return failed


@celery_app.task(name=SYNC_RUN_SWEEP_TASK)
def sweep_abandoned_sync_runs_task() -> int:
    """Beat entrypoint: one sweep over abandoned sync runs."""
    return sweep_abandoned_sync_runs()
