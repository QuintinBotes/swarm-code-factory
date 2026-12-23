"""Deleting a workspace removes all it owns, nothing else, and keeps its audit record (#949).

On Postgres: the append-only triggers and the foreign keys are the database's.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from sqlalchemy import (
    Engine,
    Table,
    create_engine,
    delete,
    func,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from scf_api.settings import get_settings
from scf_contracts.audit import AuditEvent
from scf_db.audit.chain import verify_chain
from scf_db.audit.writer import SqlAuditWriter
from scf_db.base import AUDIT_TABLES, Base, allow_erasing
from scf_db.migration_utils import build_alembic_config
from scf_db.models import AuditLog, KnowledgeSyncRun, Task, User, Workspace
from scf_db.models.enums import RunStatus, UserRole
from scf_db.testing import seed_workspace
from scf_db.workspace_tables import owned_by, owned_tables
from scf_worker import workspace_deletion
from scf_worker.celery_app import RELIABILITY
from scf_worker.workspace_deletion import (
    DeletionRunningError,
    OutOfTimeError,
    delete_workspace,
    sweep_deleted,
    workspace_dirs,
)

pytestmark = pytest.mark.usefixtures("pg_engine")

Seeded = tuple[uuid.UUID, dict[str, uuid.UUID]]


@pytest.fixture
def db(pg_engine: Engine) -> Iterator[Engine]:
    Base.metadata.create_all(pg_engine)
    try:
        yield pg_engine
    finally:
        Base.metadata.drop_all(pg_engine)


@pytest.fixture
def migrated(postgres_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    """A database that the migrations made: it has foreign keys the models leave out."""
    monkeypatch.delenv("SCF_DATABASE_URL", raising=False)
    admin = create_engine(postgres_url, isolation_level="AUTOCOMMIT")
    url = make_url(postgres_url).set(database=f"scf_test_949_{uuid.uuid4().hex[:8]}")
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{url.database}"'))
    engine = create_engine(url)
    try:
        config = build_alembic_config(url.render_as_string(hide_password=False))
        command.upgrade(config, "head")
        # Down and up again, for a database older than the models (the baseline is them).
        command.downgrade(config, "0114_failed_task")
        assert len(_audit_keys(engine)) == 4
        command.upgrade(config, "head")
        assert _audit_keys(engine) == []
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{url.database}" WITH (FORCE)'))
        admin.dispose()


def _audit_keys(engine: Engine) -> list[Any]:
    return [key for table in AUDIT_TABLES for key in inspect(engine).get_foreign_keys(table)]


def test_it_works_on_a_migrated_database(migrated: Engine) -> None:
    with migrated.begin() as connection:
        (gone, _), (kept, _) = (seed_workspace(connection, name) for name in ("ws-a", "ws-b"))
    _finish(migrated, gone)
    before = {t.name: _rows(migrated, t, kept) for t in owned_tables()}
    assert _delete(migrated, gone)
    for table in owned_tables():
        assert _rows(migrated, table, kept) == before[table.name], table.name
        if table.name not in AUDIT_TABLES:
            assert _rows(migrated, table, gone) == [], table.name


def _finish(engine: Engine, workspace_id: uuid.UUID) -> None:
    """The seeder leaves every status at its first value; end what can run."""
    ended = {"workflow_run": "status", "agent_run": "status", "knowledge_sync_run": "status"}
    with engine.begin() as connection:
        for name, column in ended.items():
            table = Base.metadata.tables[name]
            connection.execute(
                update(table)
                .where(owned_by(table, workspace_id))
                .values({column: RunStatus.SUCCEEDED})
            )
        deployment = Base.metadata.tables["deployment"]
        connection.execute(
            update(deployment)
            .where(owned_by(deployment, workspace_id))
            .values(state=deployment.c.state.type.python_type("succeeded"))
        )


@pytest.fixture
def two(db: Engine) -> list[Seeded]:
    with db.begin() as connection:
        seeded = [seed_workspace(connection, name) for name in ("ws-gone", "ws-kept")]
    for workspace_id, _ in seeded:
        _finish(db, workspace_id)
    return seeded


def _rows(engine: Engine, table: Table, workspace_id: uuid.UUID) -> list[Any]:
    with engine.connect() as connection:
        rows = connection.execute(select(table).where(owned_by(table, workspace_id)))
        return [tuple(map(str, row)) for row in rows]


def _delete(
    engine: Engine, workspace_id: uuid.UUID, dirs: list[Path] | None = None, seconds: float = 240
) -> Any:
    factory = sessionmaker(bind=engine, class_=Session)
    return delete_workspace(
        factory, workspace_id, dirs or [], seconds=seconds, actor_label="user:a@x.test"
    )


def test_every_owned_table_is_emptied_and_the_other_workspace_is_untouched(
    db: Engine, two: list[Seeded]
) -> None:
    (gone, _), (kept, _) = two
    before = {t.name: _rows(db, t, kept) for t in owned_tables()}
    assert all(before.values()), "the seeder left a table empty"

    counts = _delete(db, gone)

    owned = {t.name for t in owned_tables()} - set(AUDIT_TABLES)
    assert counts.keys() == owned
    for table in owned_tables():
        if table.name not in AUDIT_TABLES:
            assert _rows(db, table, gone) == [], table.name
        assert _rows(db, table, kept) == before[table.name], table.name
    with db.connect() as connection:
        # Only these two: another test's workspace may still be in this database.
        names = select(Workspace.name).where(Workspace.id.in_([gone, kept]))
        assert connection.scalars(names).all() == ["ws-kept"]


def test_the_audit_record_stays_and_its_chain_still_verifies(db: Engine, two: list[Seeded]) -> None:
    gone, _ = two[0]
    _delete(db, gone)
    for table in ("audit_log", "marketplace_audit_log", "audit_chain_head"):
        assert _rows(db, Base.metadata.tables[table], gone)

    with Session(db) as session:
        workspace = Workspace(name="C", slug="c-949")
        session.add(workspace)
        session.flush()
        user = User(workspace_id=workspace.id, email="a@x.test", role=UserRole.ADMIN)
        session.add(user)
        session.flush()
        workspace_id, user_id = workspace.id, user.id
        SqlAuditWriter(session).emit(
            AuditEvent(workspace_id=workspace_id, action="x.y", actor_id=user_id)
        )
        session.commit()
    _delete(db, workspace_id)
    with Session(db) as session:
        kept = session.scalars(
            select(AuditLog).where(AuditLog.workspace_id == workspace_id).order_by(AuditLog.seq)
        ).all()
        assert [row.action for row in kept] == ["x.y", "workspace.deleted"]
        assert kept[0].actor_id == user_id  # they are gone, and the entry still names them
        assert kept[1].actor_label == "user:a@x.test" and kept[1].details["rows"] == {"app_user": 1}
        assert verify_chain(session, workspace_id).ok


def test_delivered_twice_it_does_nothing_the_second_time(db: Engine, two: list[Seeded]) -> None:
    assert _delete(db, two[0][0])
    assert _delete(db, two[0][0]) is None


def test_a_second_copy_changes_nothing_while_the_first_runs(
    db: Engine, two: list[Seeded], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (gone, _), (kept, _) = two
    directory = tmp_path / str(gone)
    directory.mkdir()
    remove, second = workspace_deletion._remove, []

    def meanwhile(path: Path, workspace_id: uuid.UUID) -> None:
        """The first copy has deleted the rows, and has not committed."""
        with pytest.raises(DeletionRunningError):
            _delete(db, gone, [directory])
        second.append(directory.is_dir())
        assert _delete(db, kept)  # another workspace's deletion does not wait
        remove(path, workspace_id)

    monkeypatch.setattr(workspace_deletion, "_remove", meanwhile)
    assert _delete(db, gone, [directory])
    assert second == [True] and not directory.exists()
    with Session(db) as session:
        deleted = select(AuditLog.id).where(
            AuditLog.workspace_id == gone, AuditLog.action == "workspace.deleted"
        )
        assert len(session.scalars(deleted).all()) == 1


def test_a_deletion_whose_connection_is_lost_starts_over(
    db: Engine, two: list[Seeded], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = two[0][0]
    directory = tmp_path / str(gone)
    directory.mkdir()
    before = {t.name: _rows(db, t, gone) for t in owned_tables() if t.name not in AUDIT_TABLES}

    def killed(*_: Any) -> None:
        with db.connect() as connection:
            connection.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory'"
                    " AND database ="
                    " (SELECT oid FROM pg_database WHERE datname = current_database())"
                )
            )

    with monkeypatch.context() as patch:
        patch.setattr(workspace_deletion, "_remove", killed)
        with pytest.raises(DBAPIError):
            _delete(db, gone, [directory])
    assert {name: _rows(db, Base.metadata.tables[name], gone) for name in before} == before
    assert _delete(db, gone, [directory])  # delivered again
    assert not directory.exists()


def test_the_copy_that_finds_a_deletion_running_looks_until_it_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the task itself: Celery gives up after three retries unless told otherwise."""
    looks: list[int] = []

    def running(*_: Any, **__: Any) -> dict[str, int]:
        looks.append(1)
        if len(looks) < 10:
            raise DeletionRunningError
        return {"task": 1}

    monkeypatch.setattr(workspace_deletion, "delete_workspace", running)
    monkeypatch.setattr(workspace_deletion, "create_session_factory", lambda: None)
    monkeypatch.setattr(workspace_deletion, "workspace_dirs", lambda _: [])
    result = workspace_deletion.delete_workspace_task.apply([str(uuid.uuid4())])
    assert len(looks) == 10
    assert result.get() == {"task": 1}


def test_it_keeps_to_the_ordinary_task_limit() -> None:
    """A longer one would hold up inserts, and the redelivery of every lost task."""
    task = workspace_deletion.delete_workspace_task
    assert task.time_limit == RELIABILITY.task_time_limit
    assert task.soft_time_limit == RELIABILITY.task_soft_time_limit


@pytest.mark.parametrize("stuck", ["statement", "between"])
def test_one_that_needs_too_long_changes_nothing_and_says_so(
    db: Engine, two: list[Seeded], monkeypatch: pytest.MonkeyPatch, stuck: str
) -> None:
    gone = two[0][0]
    before = {t.name: _rows(db, t, gone) for t in owned_tables() if t.name not in AUDIT_TABLES}

    def slow(session: Session, *_: Any) -> None:
        if stuck == "statement":  # Postgres itself has to end it
            session.execute(text("SELECT pg_sleep(30)"))
        time.sleep(1.1)

    monkeypatch.setattr(workspace_deletion, "allow_erasing", slow)
    with pytest.raises((OperationalError, OutOfTimeError)):
        _delete(db, gone, seconds=1)
    assert {name: _rows(db, Base.metadata.tables[name], gone) for name in before} == before
    with Session(db) as session:
        [entry] = session.scalars(
            select(AuditLog).where(AuditLog.action == "workspace.deletion_failed")
        )
    assert entry.workspace_id == gone and "SCF_TASK_SOFT_TIME_LIMIT" in entry.details["reason"]


def test_it_is_refused_while_work_is_unfinished(
    db: Engine, two: list[Seeded], tmp_path: Path
) -> None:
    gone = two[0][0]
    (tmp_path / str(gone)).mkdir()
    with Session(db) as session:
        session.execute(
            update(KnowledgeSyncRun)
            .where(KnowledgeSyncRun.workspace_id == gone)
            .values(status=RunStatus.RUNNING)
        )
        session.commit()
    assert _delete(db, gone, [tmp_path / str(gone)]) is None
    assert (tmp_path / str(gone)).is_dir()
    with Session(db) as session:
        assert session.get(Workspace, gone) is not None
        refused = select(AuditLog.details).where(AuditLog.action == "workspace.deletion_refused")
        assert session.scalars(refused).all() == [{"unfinished": {"knowledge_syncs": 1}}]


def test_its_directories_go_and_a_failure_there_keeps_the_rows(
    db: Engine, two: list[Seeded], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (gone, _), (kept, _) = two
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_text("x")
    for name in (gone, kept):
        (tmp_path / "specs" / str(name)).mkdir(parents=True)
        (tmp_path / "specs" / str(name) / "a.md").write_text("x")
    (tmp_path / "mirrors").mkdir()
    (tmp_path / "mirrors" / str(gone)).symlink_to(outside)
    dirs = [tmp_path / d / str(gone) for d in ("specs", "mirrors", "never-made")]

    def full(*_: Any) -> None:
        raise OSError("busy")

    with monkeypatch.context() as patch:
        patch.setattr(workspace_deletion.shutil, "rmtree", full)
        with pytest.raises(OSError, match="busy"):
            _delete(db, gone, dirs)
    with Session(db) as session:
        assert session.scalar(select(func.count(Task.id)).where(Task.workspace_id == gone)) == 1

    _delete(db, gone, dirs)
    assert not any(path.exists() or path.is_symlink() for path in dirs)
    assert (outside / "file").exists() and (tmp_path / "specs" / str(kept) / "a.md").exists()


def test_another_worker_removes_its_own_copies_only_on_proof(
    db: Engine, two: list[Seeded], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In Helm each worker pod has its own disk, which the deletion itself cannot reach."""
    (gone, _), (kept, _) = two
    factory = sessionmaker(bind=db, class_=Session)
    disk = [tmp_path / "mirrors", tmp_path / "deps-cache", tmp_path / "never-made"]
    others = [str(kept), str(uuid.uuid4()), gone.hex, f"{gone}.old", "mirror"]
    for parent in disk[:2]:
        for name in (str(gone), *others):
            (parent / name).mkdir(parents=True)

    assert sweep_deleted(factory, disk) == []  # it is still there
    _delete(db, gone)

    def busy(*_: Any) -> None:
        raise OSError("busy")

    with monkeypatch.context() as patch:
        patch.setattr(workspace_deletion.shutil, "rmtree", busy)
        assert sweep_deleted(factory, disk) == []
    assert sorted(sweep_deleted(factory, disk)) == sorted(p / str(gone) for p in disk[:2])
    for parent in disk[:2]:
        assert sorted(path.name for path in parent.iterdir()) == sorted(others)


def test_a_database_that_is_empty_or_away_removes_nothing(db: Engine, tmp_path: Path) -> None:
    (tmp_path / str(uuid.uuid4())).mkdir()
    assert sweep_deleted(sessionmaker(bind=db, class_=Session), [tmp_path]) == []
    away = create_engine("postgresql+psycopg://x:x@127.0.0.1:1/x")
    with pytest.raises(DBAPIError):
        sweep_deleted(sessionmaker(bind=away, class_=Session), [tmp_path])
    assert len(list(tmp_path.iterdir())) == 1


def test_only_a_directory_named_after_the_workspace_is_removed(
    db: Engine, two: list[Seeded], tmp_path: Path
) -> None:
    with pytest.raises(ValueError, match="not a directory of workspace"):
        _delete(db, two[0][0], [tmp_path])
    assert tmp_path.is_dir()


def test_the_directories_are_the_workspaces_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(tmp_path / "mirrors"))
    monkeypatch.setenv("SCF_KNOWLEDGE_SYNC_ROOT", str(tmp_path / "sync"))
    monkeypatch.setenv("SCF_SANDBOX_WORKTREE_ROOT", str(tmp_path / "trees"))
    workspace_id = uuid.uuid4()
    get_settings.cache_clear()
    try:
        dirs = workspace_dirs(workspace_id)
    finally:
        get_settings.cache_clear()
    assert {path.name for path in dirs} == {str(workspace_id)}
    assert {tmp_path / "mirrors", tmp_path / "sync", tmp_path / "trees" / "deps-cache"} < {
        path.parent for path in dirs
    }


def test_naming_a_workspace_opens_no_other_append_only_row(db: Engine, two: list[Seeded]) -> None:
    (gone, _), (kept, _) = two
    recording = Base.metadata.tables["run_recording"]
    audit = Base.metadata.tables["audit_log"]
    for statement in (
        delete(recording).where(owned_by(recording, kept)),
        update(recording).where(owned_by(recording, gone)).values(model="x"),
        delete(audit).where(owned_by(audit, gone)),
    ):
        with Session(db) as session, pytest.raises(DBAPIError, match="append-only"):
            allow_erasing(session, gone)
            session.execute(statement)
    with Session(db) as session:  # it held for one transaction only
        allow_erasing(session, gone)
        session.commit()
        with pytest.raises(DBAPIError, match="append-only"):
            session.execute(delete(recording).where(owned_by(recording, gone)))
