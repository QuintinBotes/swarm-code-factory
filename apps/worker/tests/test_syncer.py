"""Tests for the worker syncer task (plan Task 1.4 — full + incremental sync).

Hermetic: in-memory SQLite-backed :class:`KnowledgeService`, deterministic
embedding, fixture reranker. No network, no live Redis/Celery broker.
"""

from __future__ import annotations

import json
import subprocess
import uuid
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from celery.app.trace import get_log_policy, log_policy_expected, log_policy_unexpected
from celery.exceptions import Retry, SoftTimeLimitExceeded
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.crypto import HmacAeadCipher
from scf_api.auth.vault import SecretVault
from scf_api.observability.audit import AuditLog
from scf_api.services.pm_service import PMConnectionService
from scf_api.settings import Settings
from scf_contracts import KnowledgeScope
from scf_contracts.enums import APIKeyKind, SyncMode
from scf_db.base import Base
from scf_db.models import (
    KnowledgeSource,
    KnowledgeSyncRun,
    Project,
    RepositoryConnection,
    RetrievalChunk,
    Workspace,
)
from scf_db.models.enums import PMConnectionStatus, PMProvider, RunStatus
from scf_db.models.pm import PMConnection
from scf_db.session import create_session_factory
from scf_integrations.code_hosts.github import GitHubAppCredentials
from scf_integrations.errors import GitHubError
from scf_integrations.github import RetryPolicy
from scf_knowledge import (
    DeterministicEmbeddingClient,
    FixtureRerankerClient,
    KnowledgeService,
)
from scf_knowledge.sync import (
    SYNC_BATCH_FILES,
    FileReading,
    OutsideSyncRootError,
    resolve_sync_root,
)
from scf_worker import syncer
from scf_worker.beat import BEAT_SCHEDULE, SYNC_RUN_SWEEP_TASK
from scf_worker.celery_app import celery_app
from scf_worker.syncer import (
    ABANDONED,
    TRACKER_NOT_CONNECTED,
    TrackerNotConnectedError,
    delete_source_task,
    github_tracker_client,
    sweep_abandoned_sync_runs,
    sync_files,
    sync_repo,
    sync_source_task,
    workspace_tracker_client,
)

WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")


@pytest.fixture
def tmp_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Each test's directory is the source workspace's sync directory, as on a server."""
    directory = tmp_path_factory.mktemp("sync") / str(WORKSPACE_ID)
    directory.mkdir()
    return directory


@pytest.fixture(autouse=True)
def _sync_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker's configured sync root: the parent of the workspace's directory."""
    monkeypatch.setattr(syncer, "knowledge_sync_root", lambda: str(tmp_path.parent))


@pytest.fixture
def session_factory() -> sessionmaker[Session]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return create_session_factory(engine)


@pytest.fixture
def source_id(session_factory: sessionmaker[Session]) -> uuid.UUID:
    with session_factory() as session:
        workspace = Workspace(id=WORKSPACE_ID, name="Acme", slug="acme")
        session.add(workspace)
        session.flush()
        source = KnowledgeSource(
            workspace_id=workspace.id, kind="repo", name="api", uri="github.com/org/api"
        )
        session.add(source)
        session.flush()
        src_id = source.id
        session.commit()
    return src_id


@pytest.fixture
def service(session_factory: sessionmaker[Session]) -> KnowledgeService:
    return KnowledgeService.from_session_factory(
        session_factory,
        DeterministicEmbeddingClient(dimension=256),
        FixtureRerankerClient(),
    )


FILES = {
    "auth.py": "def validate_jwt(token):\n    return verify(token)\n",
    "README.md": "# Service\n\nValidates oauth jwt tokens.\n",
}


def test_sync_files_indexes_then_prunes(service: KnowledgeService, source_id: uuid.UUID) -> None:
    first = sync_files(service, str(source_id), FILES)
    assert first.indexed > 0

    # Drop README -> a pruning full sync removes its chunks.
    pruned = sync_files(service, str(source_id), {"auth.py": FILES["auth.py"]})
    assert pruned.deleted > 0


def test_sync_files_is_idempotent(service: KnowledgeService, source_id: uuid.UUID) -> None:
    first = sync_files(service, str(source_id), FILES)
    second = sync_files(service, str(source_id), FILES)
    assert first.indexed > 0
    assert second.indexed == 0


def test_celery_task_is_registered() -> None:
    from scf_worker.celery_app import celery_app

    assert "scf.knowledge.sync_source" in celery_app.tasks
    assert sync_source_task.name == "scf.knowledge.sync_source"


def test_sync_repo_full_sync_from_tree(
    service: KnowledgeService, source_id: uuid.UUID, tmp_path: Path
) -> None:
    (tmp_path / "auth.py").write_text(FILES["auth.py"])
    (tmp_path / "README.md").write_text(FILES["README.md"])
    result = sync_repo(service, str(source_id), str(tmp_path), mode=SyncMode.FULL)
    assert result.indexed > 0
    assert result.source_id == str(source_id)


def test_sync_source_task_with_files(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    source_id: uuid.UUID,
) -> None:
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    result = sync_source_task(str(source_id), files=FILES)
    assert isinstance(result, dict)
    assert result["indexed"] > 0


def test_sync_source_task_with_root(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    source_id: uuid.UUID,
    tmp_path: Path,
) -> None:
    (tmp_path / "auth.py").write_text(FILES["auth.py"])
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    result = sync_source_task(str(source_id), root=str(tmp_path))
    assert isinstance(result, dict)
    assert result["indexed"] > 0


def test_sync_source_task_requires_files_or_root(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    source_id: uuid.UUID,
) -> None:
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    with pytest.raises(ValueError, match="requires either"):
        sync_source_task(str(source_id))


def _pending_run(session_factory: sessionmaker[Session], source_id: uuid.UUID) -> str:
    with session_factory() as session:
        source = session.get(KnowledgeSource, source_id)
        assert source is not None
        run = KnowledgeSyncRun(
            workspace_id=source.workspace_id,
            knowledge_source_id=source_id,
            mode=SyncMode.FULL,
            status=RunStatus.PENDING,
        )
        session.add(run)
        session.commit()
        return str(run.id)


def _run(session_factory: sessionmaker[Session], run_id: str) -> KnowledgeSyncRun:
    with session_factory() as session:
        run = session.get(KnowledgeSyncRun, uuid.UUID(run_id))
        assert run is not None
        return run


def test_sync_source_task_reports_a_tree_syncs_progress_on_its_run(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    tmp_path: Path,
) -> None:
    files = 2 * SYNC_BATCH_FILES + 50
    for i in range(files):
        (tmp_path / f"m{i}.py").write_text(f"def f{i}():\n    return {i}\n")
    (tmp_path / "blob.bin").write_bytes(b"\0\1")
    (tmp_path / "data.txt").write_bytes(b"\xff\0binary")  # skipped: not text
    run_id = _pending_run(session_factory, source_id)
    seen: list[tuple[str, int]] = []
    update = syncer._update_run

    def spy(store: KnowledgeService, rid: str | None, **fields: Any) -> None:
        update(store, rid, **fields)
        seen.append((_run(session_factory, run_id).status.value, fields.get("resources_seen", -1)))

    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    monkeypatch.setattr(syncer, "_update_run", spy)
    sync_source_task(str(source_id), root=str(tmp_path), sync_run_id=run_id)

    # Running through one update per written batch, then the end.
    assert seen[:-1] == [("running", n) for n in (SYNC_BATCH_FILES, 2 * SYNC_BATCH_FILES, files)]
    run = _run(session_factory, run_id)
    assert run.status == RunStatus.SUCCEEDED and run.error is None
    assert run.resources_seen == files and run.resources_skipped == 1
    # Why each file was left out is on the run too (#588).
    assert run.files_skipped == {"not_text": 1}
    assert run.files_skipped_sample == ["data.txt (not_text)"]
    assert run.chunks_indexed > 0 and run.started_at and run.finished_at


def test_sync_source_task_marks_its_run_failed_when_the_sync_raises(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    tmp_path: Path,
) -> None:
    run_id = _pending_run(session_factory, source_id)
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    with pytest.raises(ValueError, match="base_ref"):
        sync_source_task(str(source_id), root=str(tmp_path), mode="incremental", sync_run_id=run_id)
    run = _run(session_factory, run_id)
    assert run.status == RunStatus.FAILED and run.finished_at is not None
    assert "base_ref" in (run.error or "")


def _chunk_count(session_factory: sessionmaker[Session], source_id: uuid.UUID) -> int:
    with session_factory() as session:
        return (
            session.scalar(
                select(func.count(RetrievalChunk.id)).where(
                    RetrievalChunk.knowledge_source_id == source_id
                )
            )
            or 0
        )


@pytest.mark.parametrize("swapped", ["root", "parent"])
def test_a_link_swapped_in_after_the_api_check_fails_the_run_and_indexes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    tmp_path: Path,
    swapped: str,
) -> None:
    sibling = tmp_path.parent / "00000000-0000-0000-0000-0000000000b2"  # another workspace
    (sibling / "repo").mkdir(parents=True)
    (sibling / "repo" / "theirs.py").write_text(f"{_PLANTED} = 1\n")
    repo = tmp_path / "parent" / "repo"
    repo.mkdir(parents=True)
    (repo / "mine.py").write_text("mine = 1\n")
    # What the API checked and enqueued, before the swap.
    checked = resolve_sync_root(str(tmp_path.parent), WORKSPACE_ID, "parent/repo")
    if swapped == "root":
        repo.rename(repo.with_name("moved"))
        repo.symlink_to(sibling / "repo", target_is_directory=True)
    else:
        repo.parent.rename(tmp_path / "moved")
        repo.parent.symlink_to(sibling, target_is_directory=True)
    run_id = _pending_run(session_factory, source_id)
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)

    with pytest.raises(OutsideSyncRootError):
        sync_source_task(str(source_id), root=checked, sync_run_id=run_id)

    run = _run(session_factory, run_id)
    assert run.status == RunStatus.FAILED
    assert run.error == "path is outside the workspace's sync directory"
    assert _chunk_count(session_factory, source_id) == 0


def test_a_worker_without_a_sync_root_fails_the_run_and_indexes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    tmp_path: Path,
) -> None:
    (tmp_path / "a.py").write_text("a = 1\n")
    run_id = _pending_run(session_factory, source_id)
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    monkeypatch.setattr(syncer, "knowledge_sync_root", lambda: None)
    with pytest.raises(ValueError, match="no knowledge sync root"):
        sync_source_task(str(source_id), root=str(tmp_path), sync_run_id=run_id)
    assert _run(session_factory, run_id).status == RunStatus.FAILED
    assert _chunk_count(session_factory, source_id) == 0


_PLANTED = "planted-marker-5b8e"


def _linked_outside(tmp_path: Path) -> Path:
    outside = tmp_path / "outside.txt"
    outside.write_text(f"{_PLANTED}\n", encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".scf").mkdir(parents=True)
    (repo / ".scf" / "policy.yaml").symlink_to(outside)
    return repo


def _invalid(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".scf").mkdir(parents=True)
    (repo / ".scf" / "policy.yaml").write_text(
        f"knowledge_rules: {{index_paths: {{{_PLANTED}: 1}}}}\n", encoding="utf-8"
    )
    return repo


@pytest.mark.parametrize(
    ("make_repo", "reason"),
    [
        (_linked_outside, "policy file is not a regular file in the repository"),
        (_invalid, "policy file is not valid"),
    ],
)
def test_a_refused_policy_fails_the_run_with_a_fixed_reason(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    tmp_path: Path,
    make_repo: Callable[[Path], Path],
    reason: str,
) -> None:
    repo = make_repo(tmp_path)
    (repo / "app.py").write_text("app = 1\n", encoding="utf-8")
    run_id = _pending_run(session_factory, source_id)
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)

    with pytest.raises(ValueError):
        sync_source_task(str(source_id), root=str(repo), sync_run_id=run_id)

    run = _run(session_factory, run_id)
    assert run.status == RunStatus.FAILED and run.error == reason


def test_a_validation_error_never_reaches_the_run_error(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    tmp_path: Path,
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        return TypeAdapter(int).validate_python(_PLANTED)

    run_id = _pending_run(session_factory, source_id)
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    monkeypatch.setattr(syncer, "sync_repo", refuse)
    with pytest.raises(ValidationError):
        sync_source_task(str(source_id), root=str(tmp_path), sync_run_id=run_id)
    assert _run(session_factory, run_id).error == "ValidationError"


def test_a_failed_runs_error_names_gits_cause_without_server_paths(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    tmp_path: Path,
) -> None:
    root = _git_repo(tmp_path / "secret-root")
    run_id = _pending_run(session_factory, source_id)
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    with pytest.raises(subprocess.CalledProcessError):
        sync_source_task(
            str(source_id),
            root=str(root),
            mode="incremental",
            base_ref="no-such-ref",
            sync_run_id=run_id,
        )
    error = _run(session_factory, run_id).error or ""
    assert error.startswith("git failed: fatal:") and "no-such-ref" in error
    assert "secret-root" not in error and str(tmp_path) not in error


def test_a_git_errors_server_paths_are_scrubbed() -> None:
    # A missing root is refused before git runs (#563), so feed git's stderr directly.
    exc = subprocess.CalledProcessError(
        128, ["git"], stderr="fatal: cannot change to '/srv/secret-root/missing': No such file\n"
    )
    assert syncer._failure(exc) == "git failed: fatal: cannot change to '<path>': No such file"


def _git_repo(root: Path) -> Path:
    root.mkdir()
    (root / "a.py").write_text("a = 1\n")
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "init"]):
        subprocess.run(
            ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            check=True,
        )
    return root


def test_the_worker_refuses_a_second_run_of_a_source_while_one_runs(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
) -> None:
    running = _pending_run(session_factory, source_id)
    syncer._update_run(service, running, status=RunStatus.RUNNING)
    second = _pending_run(session_factory, source_id)
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    monkeypatch.setattr(syncer, "_sync", lambda *a: pytest.fail("a second run synced"))

    out = sync_source_task(str(source_id), files=FILES, sync_run_id=second)

    assert out == {"refused": True, "running_sync_run_id": running}
    refused = _run(session_factory, second)
    assert refused.status == RunStatus.FAILED and refused.finished_at is not None
    assert refused.error == f"sync run {running} of this source is already running"
    assert _run(session_factory, running).status == RunStatus.RUNNING


def test_a_deletion_that_fails_part_way_is_reported_and_a_second_one_finishes_it(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
) -> None:
    """#673: the run shows the failure; the source keeps its remaining chunks."""
    monkeypatch.setattr("scf_knowledge.stores._IN_PAGE", 1)
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    sync_files(service, str(source_id), FILES)
    before = _chunk_count(session_factory, source_id)
    assert before > 1
    run_id = _pending_run(session_factory, source_id)
    store = service._require_store()
    delete_in = store._delete_in
    pages: list[int] = []

    def fail_on_the_second_page(*args: Any, **options: Any) -> int:
        if pages:
            raise ConnectionError("the database went away")
        pages.append(1)
        return delete_in(*args, **options)

    with monkeypatch.context() as broken:
        broken.setattr(store, "_delete_in", fail_on_the_second_page)
        with pytest.raises(ConnectionError):
            delete_source_task(str(source_id), sync_run_id=run_id)

    run = _run(session_factory, run_id)
    assert (run.status, run.chunks_deleted) == (RunStatus.FAILED, 1)
    assert run.error == "ConnectionError"
    assert _chunk_count(session_factory, source_id) == before - 1
    # A redelivered copy of the failed task deletes nothing.
    refused = {"refused": True, "sync_run_status": "failed"}
    assert delete_source_task(str(source_id), sync_run_id=run_id) == refused

    again = _pending_run(session_factory, source_id)
    out = delete_source_task(str(source_id), sync_run_id=again)
    assert out == {"source_id": str(source_id), "chunks_deleted": before - 1}
    assert _chunk_count(session_factory, source_id) == 0
    with session_factory() as session:
        assert session.get(KnowledgeSource, source_id) is None


def test_the_api_names_the_registered_deletion_task() -> None:
    from scf_api.routers.knowledge import DELETE_SOURCE_TASK

    assert delete_source_task.name == DELETE_SOURCE_TASK
    assert DELETE_SOURCE_TASK in celery_app.tasks
    assert delete_source_task.soft_time_limit == sync_source_task.soft_time_limit


def test_sync_tasks_get_their_own_time_limit_far_above_the_worker_default() -> None:
    # The worker-wide soft limit is 300 s; a full tree sync needs far more (#585).
    assert syncer.SYNC_TIME_LIMIT_ENV == "SCF_KNOWLEDGE_SYNC_TIME_LIMIT"
    assert sync_source_task.soft_time_limit == syncer.SYNC_TIME_LIMIT == 3600
    assert sync_source_task.time_limit == 3900


def _raise(exc: BaseException) -> None:
    raise exc


def _masked(exc: BaseException) -> None:
    """Raise ``exc``, then a database error while unwinding, as a closing session does."""
    try:
        raise exc
    except BaseException:
        raise RuntimeError("sending query failed: another command is already in progress")  # noqa: B904  # chained implicitly, as when a session closes


@pytest.mark.parametrize("masked", [False, True])
def test_the_time_limit_fails_the_run_naming_the_limit_and_the_files_done(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    tmp_path: Path,
    masked: bool,
) -> None:
    for i in range(2 * SYNC_BATCH_FILES):
        (tmp_path / f"m{i}.py").write_text(f"def f{i}():\n    return {i}\n")
    run_id = _pending_run(session_factory, source_id)
    index, batches = service.index, []

    def time_out_on_the_second_batch(*args: Any, **kwargs: Any) -> Any:
        batches.append(1)
        if len(batches) == 2:
            (_masked if masked else _raise)(SoftTimeLimitExceeded())
        return index(*args, **kwargs)

    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    monkeypatch.setattr(service, "index", time_out_on_the_second_batch)
    with pytest.raises((SoftTimeLimitExceeded, RuntimeError)):
        sync_source_task(str(source_id), root=str(tmp_path), sync_run_id=run_id)

    run = _run(session_factory, run_id)
    assert run.status == RunStatus.FAILED and run.finished_at is not None
    assert run.error == f"time limit exceeded after {SYNC_BATCH_FILES} files"


def test_a_failure_is_recorded_on_a_fresh_connection_when_the_pooled_one_broke(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A file database: the retry drops the pool, which an in-memory one would not survive.
    engine = create_engine(f"sqlite:///{tmp_path / 'scf.db'}")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    with factory() as session:
        workspace = Workspace(name="Acme", slug="acme")
        session.add(workspace)
        session.flush()
        source = KnowledgeSource(workspace_id=workspace.id, kind="repo", name="api", uri="x")
        session.add(source)
        session.commit()
        source_id = source.id
    run_id = _pending_run(factory, source_id)
    service = KnowledgeService.from_session_factory(
        factory, DeterministicEmbeddingClient(dimension=256), FixtureRerankerClient()
    )
    broken: list[int] = []

    @event.listens_for(engine, "checkout")
    def mid_command(*args: Any) -> None:
        if broken:  # the interrupted connection, as psycopg's pre-ping meets it
            broken.pop()
            raise RuntimeError("can't change 'autocommit' now: connection in transaction status")

    def time_out(*args: Any) -> Any:
        broken.append(1)
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    monkeypatch.setattr(syncer, "_sync", time_out)
    with pytest.raises(SoftTimeLimitExceeded):
        sync_source_task(str(source_id), files=FILES, sync_run_id=run_id)

    assert broken == []  # the first attempt met the broken connection
    run = _run(factory, run_id)
    assert run.status == RunStatus.FAILED and run.error == "time limit exceeded after 0 files"
    engine.dispose()


@pytest.mark.parametrize("status", [RunStatus.RUNNING, RunStatus.SUCCEEDED, RunStatus.FAILED])
def test_the_worker_refuses_a_run_that_is_no_longer_pending(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    status: RunStatus,
) -> None:
    # A redelivered task must not reopen a run the sweep already failed (#585).
    run_id = _pending_run(session_factory, source_id)
    syncer._update_run(service, run_id, status=status, error="abandoned")
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    monkeypatch.setattr(syncer, "_sync", lambda *a: pytest.fail("a finished run synced"))

    out = sync_source_task(str(source_id), files=FILES, sync_run_id=run_id)

    assert out == {"refused": True, "sync_run_status": status.value}
    run = _run(session_factory, run_id)
    assert (run.status, run.error, run.started_at) == (status, "abandoned", None)


def test_expected_failures_are_logged_without_a_traceback() -> None:
    einfo = SimpleNamespace(internal=False)
    expected = get_log_policy(sync_source_task, einfo, ValueError("unknown ref"))
    assert expected is log_policy_expected and not expected.traceback
    assert get_log_policy(sync_source_task, einfo, RuntimeError()) is log_policy_unexpected


def _aged_run(
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    status: RunStatus,
    updated_at: datetime,
) -> str:
    run_id = _pending_run(session_factory, source_id)
    with session_factory() as session:
        run = session.get(KnowledgeSyncRun, uuid.UUID(run_id))
        assert run is not None
        run.status, run.updated_at = status, updated_at
        session.commit()
    return run_id


def test_the_sweep_fails_sync_runs_with_no_progress_past_a_configurable_timeout(
    monkeypatch: pytest.MonkeyPatch,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
) -> None:
    now = datetime.now(UTC)
    old, recent = now - timedelta(minutes=11), now - timedelta(minutes=9)
    stale = [
        _aged_run(session_factory, source_id, status, old)
        for status in (RunStatus.PENDING, RunStatus.RUNNING)
    ]
    fresh = _aged_run(session_factory, source_id, RunStatus.RUNNING, recent)
    ended = _aged_run(session_factory, source_id, RunStatus.SUCCEEDED, old)

    assert sweep_abandoned_sync_runs(session_factory, now=now) == 0  # default: an hour
    monkeypatch.setenv(syncer.SYNC_RUN_STALE_ENV, "600")
    assert sweep_abandoned_sync_runs(session_factory, now=now) == 2

    for run_id in stale:
        run = _run(session_factory, run_id)
        assert run.status == RunStatus.FAILED and run.error == ABANDONED
        assert run.finished_at is not None
    with session_factory() as session:  # and the source waits longer, as after any failure
        assert session.get_one(KnowledgeSource, source_id).failures == 1
    assert _run(session_factory, fresh).status == RunStatus.RUNNING
    assert _run(session_factory, ended).status == RunStatus.SUCCEEDED
    assert sweep_abandoned_sync_runs(session_factory, now=now) == 0
    assert SYNC_RUN_SWEEP_TASK in celery_app.tasks
    assert BEAT_SCHEDULE["knowledge-sweep-abandoned-sync-runs"]["task"] == SYNC_RUN_SWEEP_TASK


# --------------------------------------------------------------------------- #
# GitHub tracker sources (spec J §2.3)                                         #
# --------------------------------------------------------------------------- #


class _FakeGitHub:
    """``iter_pages`` over one issue in GitHub's REST shape."""

    closed = False

    def iter_pages(
        self, repo: str, path: str, params: Mapping[str, str] | None = None
    ) -> Iterator[dict[str, Any]]:
        assert repo == "org/api"
        if path == "issues":
            yield {
                "number": 7,
                "title": "Search drops hits",
                "state": "open",
                "user": {"login": "ana"},
                "labels": [],
                "body": "Steps.",
                "created_at": "2026-09-01T10:00:00Z",
            }

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def tracker_id(session_factory: sessionmaker[Session], source_id: uuid.UUID) -> uuid.UUID:
    with session_factory() as session:
        repo_source = session.get(KnowledgeSource, source_id)
        assert repo_source is not None
        tracker = KnowledgeSource(
            workspace_id=repo_source.workspace_id,
            kind="url",
            name="api tracker",
            uri="https://github.com/org/api",
            config={"tracker": "github"},
        )
        session.add(tracker)
        session.commit()
        return tracker.id


def _vault() -> SecretVault:
    return SecretVault(cipher=HmacAeadCipher(b"0" * 32))


def _connections(session_factory: sessionmaker[Session], vault: SecretVault) -> PMConnectionService:
    return PMConnectionService(session_factory=session_factory, vault=vault, audit=AuditLog())


def _connect(
    session_factory: sessionmaker[Session],
    vault: SecretVault,
    workspace_id: uuid.UUID,
    *,
    repo: str = "org/api",
    status: PMConnectionStatus = PMConnectionStatus.CONNECTED,
    base_url: str | None = None,
) -> None:
    secret = vault.put_secret(
        workspace_id=workspace_id,
        name="github issues",
        secret="ghs_from_the_vault",
        kind=APIKeyKind.INTEGRATION_TOKEN,
    )
    with session_factory() as session:
        project = Project(workspace_id=workspace_id, name="Core", key=f"C{uuid.uuid4().hex[:6]}")
        session.add(project)
        session.flush()
        session.add(
            PMConnection(
                workspace_id=workspace_id,
                provider=PMProvider.GITHUB_ISSUES,
                name="GitHub Issues",
                project_id=project.id,
                external_project_key=repo,
                external_project_id="10",
                external_base_url=base_url,
                credential_ref=str(secret.id),
                status=status,
            )
        )
        session.commit()


def _tracker(session_factory: sessionmaker[Session], tracker_id: uuid.UUID) -> KnowledgeSource:
    with session_factory() as session:
        source = session.get(KnowledgeSource, tracker_id)
        assert source is not None
        return source


def test_sync_source_task_syncs_a_tracker_through_the_client_factory(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    tracker_id: uuid.UUID,
) -> None:
    clients: list[_FakeGitHub] = []

    def factory(source: KnowledgeSource) -> _FakeGitHub:
        assert source.id == tracker_id
        clients.append(_FakeGitHub())
        return clients[-1]

    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    monkeypatch.setattr("scf_worker.syncer.tracker_client_factory", factory)

    first = sync_source_task(str(tracker_id))
    second = sync_source_task(str(tracker_id))

    assert first["indexed"] == 1
    assert (second["indexed"], second["deleted"]) == (0, 0)
    assert [c.closed for c in clients] == [True, True]


def test_a_tracker_sync_without_a_github_connection_fails_tracker_not_connected(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    tracker_id: uuid.UUID,
) -> None:
    vault = _vault()
    workspace_id = _tracker(session_factory, tracker_id).workspace_id
    # Neither another repository's connection nor a disabled one covers it.
    _connect(session_factory, vault, workspace_id, repo="org/other")
    _connect(session_factory, vault, workspace_id, status=PMConnectionStatus.DISABLED)
    connections = _connections(session_factory, vault)
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    monkeypatch.setattr(
        "scf_worker.syncer.tracker_client_factory",
        lambda source: github_tracker_client(source, connections),
    )

    with pytest.raises(TrackerNotConnectedError) as raised:
        sync_source_task(str(tracker_id))

    assert raised.value.code == TRACKER_NOT_CONNECTED == "tracker_not_connected"
    assert str(raised.value).startswith("tracker_not_connected")


def test_github_tracker_client_is_built_from_the_workspace_connection(
    session_factory: sessionmaker[Session], tracker_id: uuid.UUID
) -> None:
    vault = _vault()
    source = _tracker(session_factory, tracker_id)
    _connect(
        session_factory, vault, source.workspace_id, repo="Org/API", base_url="https://ghe.test/api"
    )
    connections = _connections(session_factory, vault)

    client = github_tracker_client(source, connections)

    [connection] = connections.list(source.workspace_id)
    # The GitHub Issues adapter's own header, base URL and retry policy.
    assert client._client.headers["Authorization"] == connections._auth_header(connection)
    assert client._client.headers["Authorization"] == "Bearer ghs_from_the_vault"
    assert str(client._client.base_url) == "https://ghe.test/api/"
    assert client._retry == RetryPolicy()
    client.close()


def test_a_tracker_at_a_private_address_is_only_read_when_the_operator_allows_it(
    session_factory: sessionmaker[Session],
    tracker_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "scf_api.security.ssrf.socket.getaddrinfo",
        lambda *_a, **_k: [(2, 1, 6, "", ("10.0.0.7", 0))],
    )
    sent: list[httpx.Request] = []

    def answer(_self: object, request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"id": 1})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", answer)
    vault = _vault()
    source = _tracker(session_factory, tracker_id)
    _connect(session_factory, vault, source.workspace_id, base_url="https://ghe.internal/api/v3")
    connections = _connections(session_factory, vault)

    client = github_tracker_client(source, connections)
    with pytest.raises(GitHubError, match="SCF_OUTBOUND_ALLOWLIST"):
        client._request("GET", "/repos/org/api/issues")
    client.close()
    assert sent == []

    allowed = Settings(outbound_allowlist=["ghe.internal"])
    monkeypatch.setattr("scf_api.services.board_transport.get_settings", lambda: allowed)
    client = github_tracker_client(source, connections)
    assert client._request("GET", "/repos/org/api/issues").status_code == 200
    client.close()
    assert [request.url.host for request in sent] == ["ghe.internal"]


@pytest.fixture
def issues_source(
    session_factory: sessionmaker[Session],
    tracker_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
) -> tuple[uuid.UUID, uuid.UUID]:
    """The tracker source bound to a connected repository, and a pending run of it."""
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    with session_factory() as session:
        source = session.get_one(KnowledgeSource, tracker_id)
        repository = RepositoryConnection(
            workspace_id=source.workspace_id, repo_id="1", name="org/api", host="github.com"
        )
        session.add(repository)
        session.flush()
        source.repository_connection_id = repository.id
        run = KnowledgeSyncRun(
            workspace_id=source.workspace_id,
            knowledge_source_id=tracker_id,
            mode=SyncMode.FULL,
            status=RunStatus.PENDING,
        )
        session.add(run)
        session.commit()
        return tracker_id, run.id


def _github_app(
    monkeypatch: pytest.MonkeyPatch,
    session_factory: sessionmaker[Session],
    answer: Callable[[httpx.Request], httpx.Response],
) -> None:
    """The workspace has a GitHub App and no GitHub Issues connection; GitHub is ``answer``."""
    monkeypatch.setattr(
        "scf_worker.finalizer.workspace_credentials",
        lambda *_a, **_kw: GitHubAppCredentials("1", "2", "key").at_server(
            "https://git.example.test/api/v3"  # the runs' server; issues stay on github.com
        ),
    )
    monkeypatch.setattr("scf_integrations.github_auth.build_app_jwt", lambda *_a, **_kw: "jwt")
    connections = _connections(session_factory, _vault())
    monkeypatch.setattr(
        "scf_worker.syncer.tracker_client_factory",
        lambda source: workspace_tracker_client(
            source, connections, session_factory, transport=httpx.MockTransport(answer)
        ),
    )


def test_an_issue_read_with_the_repositorys_github_app_is_found_by_its_text_with_a_link(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    issues_source: tuple[uuid.UUID, uuid.UUID],
) -> None:
    from scf_api.schemas.knowledge import KnowledgePassage

    source_id, run_id = issues_source
    minted: list[Any] = []

    def github(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.github.com"
        if request.url.path.endswith("/access_tokens"):
            minted.append(json.loads(request.content))
            return httpx.Response(
                201, json={"token": "ghs_one_repo", "expires_at": "2099-01-01T00:00:00Z"}
            )
        assert request.headers["authorization"] == "Bearer ghs_one_repo"
        path = request.url.path.removeprefix("/repos/org/api/")
        return httpx.Response(200, json=list(_FakeGitHub().iter_pages("org/api", path)))

    _github_app(monkeypatch, session_factory, github)

    sync_source_task(str(source_id), sync_run_id=str(run_id))

    assert minted == [
        {"repositories": ["api"], "permissions": {"issues": "read", "pull_requests": "read"}}
    ]
    assert _run(session_factory, str(run_id)).status == RunStatus.SUCCEEDED
    workspace_id = _tracker(session_factory, source_id).workspace_id
    [hit] = service.search("drops hits", KnowledgeScope(workspace_id=workspace_id))
    passage = KnowledgePassage(**hit.model_dump(), source="")
    assert (passage.path, passage.url) == ("issues/7", "https://github.com/org/api/issues/7")


def test_a_missing_or_refused_connection_fails_the_run_with_the_reason(
    monkeypatch: pytest.MonkeyPatch,
    session_factory: sessionmaker[Session],
    issues_source: tuple[uuid.UUID, uuid.UUID],
) -> None:
    source_id, run_id = issues_source
    _github_app(
        monkeypatch,
        session_factory,
        lambda _r: httpx.Response(401, json={"message": "Bad credentials"}),
    )
    with pytest.raises(GitHubError):
        sync_source_task(str(source_id), sync_run_id=str(run_id))
    refused = _run(session_factory, str(run_id))
    assert (refused.status, refused.error) == (
        RunStatus.FAILED,
        "GitHub API error 401: Bad credentials",
    )

    # The App of a workspace is not used for a repository that is no longer connected.
    with session_factory() as session:
        for repository in session.scalars(select(RepositoryConnection)):
            repository.is_active = False
        run = session.get_one(KnowledgeSyncRun, run_id)
        run.status, run.error = RunStatus.PENDING, None
        session.commit()
    with pytest.raises(TrackerNotConnectedError):
        sync_source_task(str(source_id), sync_run_id=str(run_id))
    missing = _run(session_factory, str(run_id))
    assert missing.status == RunStatus.FAILED
    assert (missing.error or "").startswith("tracker_not_connected: ")
    assert _last_synced(session_factory, source_id) is None


@pytest.mark.parametrize(
    ("config", "commit_paths"),
    [({}, 0), ({"commits": {"enabled": True, "max_count": 1}}, 1)],
    ids=["not_enabled", "enabled_bounded"],
)
def test_sync_source_task_indexes_commits_only_when_the_source_enables_them(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    tmp_path: Path,
    config: dict[str, Any],
    commit_paths: int,
) -> None:
    import subprocess

    from scf_db.models import RetrievalChunk

    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    for n in range(2):
        (tmp_path / "auth.py").write_text(f"def validate_jwt(token):\n    return {n}\n")
        subprocess.run([*git, "add", "-A"], cwd=tmp_path, check=True)
        subprocess.run([*git, "commit", "-q", "-m", f"change {n}"], cwd=tmp_path, check=True)
    with session_factory() as session:
        session.get(KnowledgeSource, source_id).config = config
        session.commit()
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)

    sync_source_task(str(source_id), root=str(tmp_path))

    with session_factory() as session:
        paths = {
            row.path
            for row in session.query(RetrievalChunk).filter_by(knowledge_source_id=source_id)
        }
    assert len({p for p in paths if p and p.startswith("commits/")}) == commit_paths


# --------------------------------------------------------------------------- #
# Freshness: a successful sync stamps last_synced_at, a failed one never does  #
# --------------------------------------------------------------------------- #


def _last_synced(session_factory: sessionmaker[Session], source_id: uuid.UUID) -> object:
    with session_factory() as session:
        source = session.get(KnowledgeSource, source_id)
        assert source is not None
        return source.last_synced_at


def test_a_successful_sync_records_freshness(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    tracker_id: uuid.UUID,
) -> None:
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    monkeypatch.setattr("scf_worker.syncer.tracker_client_factory", lambda _s: _FakeGitHub())

    sync_source_task(str(source_id), files=FILES)
    sync_source_task(str(tracker_id))

    assert _last_synced(session_factory, source_id) is not None
    assert _last_synced(session_factory, tracker_id) is not None


def test_a_failed_sync_never_records_freshness(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    tracker_id: uuid.UUID,
) -> None:
    from scf_contracts import IndexResult

    def no_connection(_source: KnowledgeSource) -> _FakeGitHub:
        raise TrackerNotConnectedError("tracker_not_connected: no GitHub Issues connection")

    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    monkeypatch.setattr("scf_worker.syncer.tracker_client_factory", no_connection)
    monkeypatch.setattr(
        "scf_worker.syncer.sync_files",
        lambda _svc, sid, _files, prune: IndexResult(source_id=sid, errors=["embedding: down"]),
    )

    with pytest.raises(TrackerNotConnectedError):
        sync_source_task(str(tracker_id))
    reported = sync_source_task(str(source_id), files=FILES)

    assert reported["errors"] == ["embedding: down"]
    assert _last_synced(session_factory, tracker_id) is None
    assert _last_synced(session_factory, source_id) is None


def test_a_tree_sync_of_a_missing_or_empty_root_fails_its_run_and_keeps_the_index(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "app.py").write_text("def app():\n    return 1\n", encoding="utf-8")
    (tmp_path / "empty").mkdir()
    sync_source_task(str(source_id), root=str(tmp_path / "repo"))
    indexed = service.source_paths(str(source_id))

    missing = _pending_run(session_factory, source_id)
    with pytest.raises(ValueError, match="missing or not a directory"):
        sync_source_task(str(source_id), root=str(tmp_path / "gone"), sync_run_id=missing)
    empty = _pending_run(session_factory, source_id)
    sync_source_task(str(source_id), root=str(tmp_path / "empty"), sync_run_id=empty)

    assert _run(session_factory, missing).status == RunStatus.FAILED
    assert "missing or not a directory" in (_run(session_factory, missing).error or "")
    assert _run(session_factory, empty).status == RunStatus.FAILED
    assert "read no files" in (_run(session_factory, empty).error or "")
    assert indexed and service.source_paths(str(source_id)) == indexed


# --------------------------------------------------------------------------- #
# Pushes: the connected repository, from the last synced commit (#948)         #
# --------------------------------------------------------------------------- #


def _git(repo: Path, *args: str) -> str:
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args]
    return subprocess.run(argv, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, **files: str | None) -> str:
    """Commit ``files`` (``None`` deletes); ``__`` in a name is a ``/``, ``_md`` its suffix."""
    for key, content in files.items():
        path = repo / key.replace("__", "/").replace("_md", ".md").replace("_yaml", ".yaml")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink() if content is None else path.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def origin(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    """The repository ``source_id`` is connected to; the worker mirrors it from here."""
    from scf_worker import dispatch

    repo = tmp_path_factory.mktemp("origin")
    _git(repo, "init", "-q", "-b", "trunk")
    with session_factory() as session:
        connection = RepositoryConnection(
            workspace_id=WORKSPACE_ID, repo_id="1", name="org/api", default_branch="trunk"
        )
        session.add(connection)
        session.flush()
        session.get_one(KnowledgeSource, source_id).repository_connection_id = connection.id
        session.commit()
    host = SimpleNamespace(
        token=lambda *_a: "t", git_remote=lambda _repo: str(repo), git_env=lambda _t: {}
    )
    monkeypatch.setattr(dispatch, "run_code_host", lambda *_a, **_k: host)
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(tmp_path_factory.mktemp("mirrors")))
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    return repo


def _pushed(session_factory: sessionmaker[Session], source_id: uuid.UUID) -> KnowledgeSyncRun:
    run_id = _pending_run(session_factory, source_id)
    sync_source_task(str(source_id), pushed=True, sync_run_id=run_id)
    return _run(session_factory, run_id)


def _synced_commit(session_factory: sessionmaker[Session], source_id: uuid.UUID) -> str | None:
    with session_factory() as session:
        return session.get_one(KnowledgeSource, source_id).last_synced_commit


def _paths(session_factory: sessionmaker[Session], source_id: uuid.UUID) -> set[str | None]:
    with session_factory() as session:
        return set(
            session.scalars(
                select(RetrievalChunk.path).where(RetrievalChunk.knowledge_source_id == source_id)
            )
        )


def test_a_push_reads_only_what_changed_since_the_last_synced_commit(
    session_factory: sessionmaker[Session], source_id: uuid.UUID, origin: Path
) -> None:
    first = _commit(origin, a_md="# A\n\none\n", b_md="# B\n\none\n", c_md="# C\n\none\n")
    run = _pushed(session_factory, source_id)
    assert (run.status, run.mode, run.resources_seen) == (RunStatus.SUCCEEDED, SyncMode.FULL, 3)
    assert _synced_commit(session_factory, source_id) == first

    _commit(origin, a_md="# A\n\ntwo\n")  # its push never arrived
    last = _commit(origin, b_md=None)
    run = _pushed(session_factory, source_id)

    assert (run.status, run.mode) == (RunStatus.SUCCEEDED, SyncMode.INCREMENTAL)
    assert run.resources_seen < 3  # c.md was not read again
    assert _paths(session_factory, source_id) == {"a.md", "c.md"}
    assert _synced_commit(session_factory, source_id) == last

    again = _pushed(session_factory, source_id)
    assert (again.status, again.resources_seen) == (RunStatus.SUCCEEDED, 0)


def test_a_file_that_waited_for_the_reader_is_read_after_the_next_push(
    monkeypatch: pytest.MonkeyPatch,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    origin: Path,
) -> None:
    monkeypatch.setenv("SCF_FILE_READER_URL", "http://127.0.0.1:1")  # it is down
    (origin / "plan.pdf").write_bytes(b"%PDF-1.7")
    _commit(origin, a_md="# A\n\none\n")
    assert _pushed(session_factory, source_id).status == RunStatus.SUCCEEDED
    assert _synced_commit(session_factory, source_id) is None

    monkeypatch.setitem(FileReading.__init__.__kwdefaults__, "ask", lambda *_: {"text": "May."})
    last = _commit(origin, a_md="# A\n\ntwo\n")  # and not the PDF
    _pushed(session_factory, source_id)
    assert _paths(session_factory, source_id) == {"a.md", "plan.pdf"}
    assert _synced_commit(session_factory, source_id) == last


def test_without_a_file_reader_a_push_reads_what_changed_and_with_one_everything_once(
    monkeypatch: pytest.MonkeyPatch,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    origin: Path,
) -> None:
    monkeypatch.setenv("SCF_FILE_READER_URL", "")
    (origin / "plan.pdf").write_bytes(b"%PDF-1.7")
    modes = []
    for said in ("one", "two", "three", "four", "five"):
        if said == "four":  # it is switched on
            monkeypatch.setenv("SCF_FILE_READER_URL", "http://reader")
            monkeypatch.setitem(
                FileReading.__init__.__kwdefaults__, "ask", lambda *_: {"text": "May."}
            )
        commit = _commit(origin, a_md=f"# A\n\n{said}\n")  # and never the PDF
        run = _pushed(session_factory, source_id)
        modes.append(run.mode.value)
        assert run.status == RunStatus.SUCCEEDED
        assert _synced_commit(session_factory, source_id) == commit
        read = {"a.md", "plan.pdf"} if said in ("four", "five") else {"a.md"}
        assert _paths(session_factory, source_id) == read
    assert modes == ["full", "incremental", "incremental", "full", "incremental"]


def test_a_push_reads_everything_when_the_last_commit_is_gone_or_the_policy_changed(
    session_factory: sessionmaker[Session], source_id: uuid.UUID, origin: Path
) -> None:
    _commit(origin, a_md="# A\n\none\n", old__b_md="# B\n\none\n")
    _pushed(session_factory, source_id)

    policy = "knowledge_rules:\n  exclude_paths: [old/**]\n"
    (origin / ".scf").mkdir()
    (origin / ".scf/policy.yaml").write_text(policy)
    _commit(origin)
    assert _pushed(session_factory, source_id).mode == SyncMode.FULL
    assert "old/b.md" not in _paths(session_factory, source_id)

    with session_factory() as session:
        session.get_one(KnowledgeSource, source_id).last_synced_commit = "f" * 40
        session.commit()
    _commit(origin, a_md="# A\n\ntwo\n")
    assert _pushed(session_factory, source_id).mode == SyncMode.FULL


def test_a_pushed_sync_that_stops_halfway_leaves_no_commit_to_continue_from(
    monkeypatch: pytest.MonkeyPatch,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    origin: Path,
) -> None:
    _commit(origin, a_md="# A\n\none\n")
    _pushed(session_factory, source_id)
    _commit(origin, a_md="# A\n\ntwo\n")

    with monkeypatch.context() as patch:
        patch.setattr(syncer, "sync_repo", lambda *_a, **_k: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            _pushed(session_factory, source_id)
    assert _synced_commit(session_factory, source_id) is None

    assert _pushed(session_factory, source_id).mode == SyncMode.FULL


def test_a_repository_that_cannot_be_fetched_fails_the_run_and_keeps_the_commit(
    monkeypatch: pytest.MonkeyPatch,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    origin: Path,
) -> None:
    from scf_worker import dispatch

    with session_factory() as session:
        session.get_one(KnowledgeSource, source_id).last_synced_commit = "a" * 40
        session.commit()
    monkeypatch.setattr(dispatch, "run_code_host", lambda *_a, **_k: None)
    run_id = _pending_run(session_factory, source_id)
    with pytest.raises(ValueError, match="no GitHub App credentials"):
        sync_source_task(str(source_id), pushed=True, sync_run_id=run_id)
    assert "no mirror of org/api" in (_run(session_factory, run_id).error or "")
    assert _synced_commit(session_factory, source_id) == "a" * 40


def test_a_pushed_sync_waits_for_the_sync_that_runs(
    session_factory: sessionmaker[Session], source_id: uuid.UUID, origin: Path
) -> None:
    _commit(origin, a_md="# A\n\none\n")
    running = _pending_run(session_factory, source_id)
    with session_factory() as session:
        session.get_one(KnowledgeSyncRun, uuid.UUID(running)).status = RunStatus.RUNNING
        session.commit()
    run_id = _pending_run(session_factory, source_id)

    with pytest.raises(Retry):  # however often it has tried
        sync_source_task.apply(
            args=[str(source_id)],
            kwargs={"pushed": True, "sync_run_id": run_id},
            retries=100,
            throw=True,
        )
    assert _run(session_factory, run_id).status == RunStatus.PENDING


def test_a_checkout_sync_records_its_commit_only_when_the_index_matches_it(
    monkeypatch: pytest.MonkeyPatch,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    _git(tmp_path, "init", "-q")
    first = _commit(tmp_path, a_md="# A\n\none\n")

    def after(**kwargs: Any) -> str | None:
        sync_source_task(str(source_id), root=str(tmp_path), **kwargs)
        return _synced_commit(session_factory, source_id)

    assert after() == first
    second = _commit(tmp_path, a_md="# A\n\ntwo\n")
    assert after(mode="incremental", base_ref=first) == second
    third = _commit(tmp_path, a_md="# A\n\nthree\n")
    # From a commit the index never matched, something between the two may be missing.
    assert after(mode="incremental", base_ref=first) is None
    assert after() == third
    (tmp_path / "a.md").write_text("# A\n\nnot committed\n")
    assert after() is None
