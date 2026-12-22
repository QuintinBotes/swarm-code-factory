"""Retention deletes finished runs' logs and unused search content, nothing else (#949).

On Postgres: the trigger that keeps recordings unchanged is the database's.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, func, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts import Chunk
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    AgentRunEvent,
    ApprovalRequest,
    AuditLog,
    KnowledgeSource,
    KnowledgeSyncRun,
    Project,
    RetrievalChunk,
    RunRecording,
    Task,
    WorkflowRun,
    Workspace,
    WorkspaceRetention,
)
from scf_db.models.enums import ApprovalGate, KnowledgeSourceKind, RunStatus, SyncMode
from scf_knowledge import PgVectorStore
from scf_worker import retention
from scf_worker.celery_app import RELIABILITY

pytestmark = pytest.mark.usefixtures("pg_engine")

NOW = datetime(2026, 6, 1, tzinfo=UTC)
OLD, RECENT = NOW - timedelta(days=31), NOW - timedelta(days=29)


def sweep(db: sessionmaker[Session], *, now: datetime) -> dict[str, dict[str, int]]:
    def again(_: uuid.UUID) -> None:
        raise AssertionError("it had time enough")

    return retention.sweep(db, now=now, seconds=3600, again=again)


@pytest.fixture
def db(pg_engine: Engine) -> Iterator[sessionmaker[Session]]:
    Base.metadata.create_all(pg_engine)
    try:
        yield sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)
    finally:
        Base.metadata.drop_all(pg_engine)


def _workspace(db: sessionmaker[Session], **days: int) -> uuid.UUID:
    with db() as session:
        row = Workspace(name="w", slug=uuid.uuid4().hex)
        session.add(row)
        session.flush()
        if days:
            session.add(WorkspaceRetention(workspace_id=row.id, **days))
        session.commit()
        return row.id


def _run(
    db: sessionmaker[Session],
    workspace_id: uuid.UUID,
    finished: datetime | None,
    *,
    workflow: datetime | bool | None = False,
    undecided: bool = False,
) -> uuid.UUID:
    """A run with a step, an event and a recording; ``workflow`` is when its workflow ended."""

    def naive(at: datetime | None) -> datetime | None:
        return at and at.replace(tzinfo=None)

    ws: dict[str, Any] = {"workspace_id": workspace_id}
    with db() as session:
        workflow_id = None
        if not isinstance(workflow, bool):
            project = Project(**ws, name="p", key=uuid.uuid4().hex[:8])
            session.add(project)
            session.flush()
            task = Task(**ws, project_id=project.id, title="t", key=uuid.uuid4().hex[:8])
            session.add(task)
            session.flush()
            parent = WorkflowRun(**ws, task_id=task.id, completed_at=naive(workflow))
            session.add(parent)
            session.flush()
            workflow_id = parent.id
            recording = RunRecording(
                **ws, workflow_run_id=workflow_id, cassette={}, content_hash="w"
            )
            session.add(recording)
        run = AgentRun(
            **ws,
            workflow_run_id=workflow_id,
            status=RunStatus.SUCCEEDED if finished else RunStatus.RUNNING,
            completed_at=naive(finished),
            steps=[{"n": 1}],
            output={"summary": "done"},
        )
        session.add(run)
        session.flush()
        session.add(
            AgentRunEvent(**ws, run_id=run.id, seq=1, type="t", enforcement="observed", ts=NOW)
        )
        session.add(RunRecording(**ws, agent_run_id=run.id, cassette={}, content_hash="r"))
        if undecided:
            session.add(
                ApprovalRequest(**ws, agent_run_id=run.id, gate=ApprovalGate.PR, summary="s")
            )
        session.commit()
        return run.id


def _has_log(db: sessionmaker[Session], run_id: uuid.UUID) -> bool:
    with db() as session:
        run = session.get_one(AgentRun, run_id)
        assert run.output == {"summary": "done"}  # the run itself always stays
        found = {
            bool(run.steps),
            bool(session.scalar(select(AgentRunEvent.id).where(AgentRunEvent.run_id == run_id))),
            bool(
                session.scalar(select(RunRecording.id).where(RunRecording.agent_run_id == run_id))
            ),
        }
    [kept] = found  # all of it, or none
    return kept


def test_only_the_logs_of_runs_finished_long_ago_go(db: sessionmaker[Session]) -> None:
    ws = _workspace(db, run_log_days=30)
    gone = [_run(db, ws, OLD), _run(db, ws, OLD, workflow=OLD)]
    kept = [
        _run(db, ws, RECENT),
        _run(db, ws, None),
        _run(db, ws, OLD, workflow=None),
        _run(db, ws, OLD, workflow=RECENT),
        _run(db, ws, OLD, undecided=True),
    ]

    with db() as session:
        changed = dict(session.execute(select(AgentRun.id, AgentRun.updated_at)).tuples().all())

    done = sweep(db, now=NOW)

    with db() as session:
        after = dict(session.execute(select(AgentRun.id, AgentRun.updated_at)).tuples().all())
    assert after == changed
    assert [_has_log(db, run) for run in gone] == [False, False]
    assert all(_has_log(db, run) for run in kept)
    # the third recording is the finished workflow's own
    assert done == {str(ws): {"runs": 2, "events": 2, "recordings": 3}}
    with db() as session:
        [entry] = session.scalars(select(AuditLog))
        assert entry.action == "workspace.retention_applied"
    assert sweep(db, now=NOW) == {}


def test_a_workspace_without_the_setting_keeps_everything(db: sessionmaker[Session]) -> None:
    unset, index_only = _workspace(db), _workspace(db, index_days=1)
    _run(db, _workspace(db, run_log_days=30), OLD)
    runs = [_run(db, unset, OLD), _run(db, index_only, OLD)]
    sweep(db, now=NOW)
    assert all(_has_log(db, run) for run in runs)


def test_a_recording_is_still_refused_to_anyone_else(db: sessionmaker[Session]) -> None:
    run = _run(db, _workspace(db), OLD)
    with db() as session, pytest.raises(DBAPIError, match="append-only"):
        session.delete(
            session.scalars(select(RunRecording).where(RunRecording.agent_run_id == run)).one()
        )
        session.flush()


def _source(
    db: sessionmaker[Session],
    workspace_id: uuid.UUID,
    synced: datetime,
    *,
    syncing: bool = False,
    uri: str = "u",
    chunks: int = 1,
) -> uuid.UUID:
    with db() as session:
        source = KnowledgeSource(
            workspace_id=workspace_id, kind=KnowledgeSourceKind.DOCUMENT, name="s", uri=uri
        )
        session.add(source)
        session.commit()
    store = PgVectorStore(db, None)
    content = [
        Chunk(content=f"hello retention {n}", path=f"{n}.md", start_line=1, end_line=1)
        for n in range(chunks)
    ]
    assert store.index(str(source.id), content).errors == []
    store.refresh_counts(str(source.id))
    with db() as session:
        session.execute(
            update(KnowledgeSource)
            .where(KnowledgeSource.id == source.id)
            .values(last_synced_at=synced.replace(tzinfo=None))
        )
        if syncing:
            session.add(
                KnowledgeSyncRun(
                    workspace_id=workspace_id,
                    knowledge_source_id=source.id,
                    mode=SyncMode.FULL,
                    status=RunStatus.RUNNING,
                )
            )
        session.commit()
    return source.id


def test_only_a_source_that_no_longer_syncs_is_emptied(db: sessionmaker[Session]) -> None:
    ws, other = _workspace(db, index_days=30), _workspace(db)
    idle = _source(db, ws, OLD)
    kept = [
        _source(db, ws, RECENT),
        _source(db, ws, OLD, syncing=True),
        _source(db, ws, OLD, uri="scf:added"),  # added by hand: nothing would fill it again
        _source(db, other, OLD),
    ]

    assert sweep(db, now=NOW) == {str(ws): {"sources": 1, "chunks": 1}}

    with db() as session:
        left = set(session.scalars(select(RetrievalChunk.knowledge_source_id)))
        source = session.get_one(KnowledgeSource, idle)
        assert (source.chunk_count, source.file_count) == (0, 0)
        # Unset, it would hold back every run of the workspace.
        assert source.last_synced_at is not None
        assert session.scalar(select(func.count()).select_from(KnowledgeSource)) == 5
    assert left == set(kept)


def test_an_emptied_source_is_read_in_full_by_its_next_sync(
    db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(db, index_days=30)
    idle, recent = _source(db, ws, OLD), _source(db, ws, RECENT)
    with db() as session:
        session.execute(update(KnowledgeSource).values(last_synced_commit="c" * 40))
        session.commit()

    def stopped(*_: Any) -> int:
        raise RuntimeError("stopped halfway")

    with monkeypatch.context() as patch:
        patch.setattr(PgVectorStore, "delete_chunks", stopped)
        with pytest.raises(RuntimeError, match="1 workspaces"):
            sweep(db, now=NOW)

    with db() as session:
        commits = dict(
            session.execute(select(KnowledgeSource.id, KnowledgeSource.last_synced_commit)).all()
        )
        [entry] = session.scalars(select(AuditLog))
    assert commits == {idle: None, recent: "c" * 40}
    # What it deleted before it stopped is not lost to the record.
    assert entry.action == "workspace.retention_started"
    assert entry.details == {"source_id": str(idle), "chunks": 1}
    assert sweep(db, now=NOW) == {str(ws): {"sources": 1, "chunks": 1}}


def test_one_workspaces_failure_does_not_stop_the_others(
    db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    bad, good = _workspace(db, run_log_days=30), _workspace(db, run_log_days=30)
    run, real = _run(db, good, OLD), retention.delete_run_logs

    def _delete(factory: Any, workspace_id: uuid.UUID, *args: Any) -> None:
        if workspace_id == bad:
            raise RuntimeError("no")
        real(factory, workspace_id, *args)

    monkeypatch.setattr(retention, "delete_run_logs", _delete)
    with pytest.raises(RuntimeError, match=str(bad)):
        sweep(db, now=NOW)
    assert not _has_log(db, run)


def test_a_sweep_that_runs_out_of_time_goes_on_in_the_next(
    db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Batch by batch, so it needs no longer limit than any other task (#949)."""
    monkeypatch.setattr(retention, "_PAGE", 1)
    monkeypatch.setattr("scf_knowledge.stores._IN_PAGE", 1)
    first, second = _workspace(db, run_log_days=30, index_days=30), _workspace(db, run_log_days=30)
    runs = [_run(db, first, OLD), _run(db, first, OLD), _run(db, second, OLD)]
    source = _source(db, first, OLD, chunks=3)
    clock = iter(range(1000))
    monkeypatch.setattr(retention.time, "monotonic", lambda: next(clock))

    done: Counter[str] = Counter()
    sweeps, queued = 0, [min(first, second)]
    while queued:
        start = queued.pop()
        sweeps += 1
        # The clock goes on one second at each look: time for three checks.
        swept = retention.sweep(db, now=NOW, seconds=4, again=queued.append, start=start)
        for counts in swept.values():
            done.update(counts)
        assert sweeps < 20, "it does not get any further"

    assert sweeps > 2
    assert not any(_has_log(db, run) for run in runs)
    assert (done["runs"], done["events"], done["recordings"], done["chunks"]) == (3, 3, 3, 3)
    with db() as session:
        assert session.get_one(KnowledgeSource, source).chunk_count == 0
        entries = session.scalars(
            select(AuditLog.details).where(AuditLog.action == "workspace.retention_applied")
        ).all()
    for kind in ("runs", "events", "recordings", "chunks"):
        assert sum(entry.get(kind, 0) for entry in entries) == done[kind]


def test_the_next_sweep_goes_on_with_the_workspace_that_was_not_finished(
    db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """From the first one again, it would never get to the later ones."""
    first, second, third = sorted(_workspace(db, run_log_days=30) for _ in range(3))
    seen: list[uuid.UUID] = []
    slow = [second]

    def delete(_: Any, workspace_id: uuid.UUID, *__: Any) -> None:
        seen.append(workspace_id)
        if workspace_id in slow:
            slow.clear()
            raise retention.OutOfTimeError

    monkeypatch.setattr(retention, "delete_run_logs", delete)
    queued: list[uuid.UUID] = []

    def again(workspace_id: uuid.UUID) -> None:
        queued.append(workspace_id)
        # A worker may take it at once: the first one must have let go of its lock.
        retention.sweep(db, now=NOW, seconds=99, again=queued.append, start=workspace_id)

    retention.sweep(db, now=NOW, seconds=99, again=again)
    assert queued == [second]
    assert seen == [first, second, second, third]


def test_a_batch_that_is_not_recorded_is_not_deleted(
    db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run(db, _workspace(db, run_log_days=30), OLD)

    def killed(*_: Any) -> None:
        raise RuntimeError("killed")

    monkeypatch.setattr(retention, "_audit", killed)
    with pytest.raises(RuntimeError, match="1 workspaces"):
        sweep(db, now=NOW)
    assert _has_log(db, run)


def test_a_second_sweep_does_nothing_while_the_first_runs(
    db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _workspace(db, run_log_days=30)
    _run(db, ws, OLD)
    real, second = retention.delete_run_logs, []

    def delete(*args: Any) -> None:
        second.append(sweep(db, now=NOW))
        real(*args)

    monkeypatch.setattr(retention, "delete_run_logs", delete)
    assert sweep(db, now=NOW) == {str(ws): {"runs": 1, "events": 1, "recordings": 1}}
    assert second == [{}]


def test_it_has_no_time_limit_of_its_own() -> None:
    """A longer one would delay the redelivery of every lost task."""
    assert retention.sweep_task.time_limit == RELIABILITY.task_time_limit
    assert retention.sweep_task.soft_time_limit == RELIABILITY.task_soft_time_limit
