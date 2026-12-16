"""Tests for the workflow run stores (plan Task 1.8).

The engine persists ``WorkflowRun`` rows through a ``WorkflowStore``. The
in-memory store is the unit-test backend; the SQLAlchemy store is the
Postgres-backed production store, here exercised against SQLite (no live DB) to
prove the DTO <-> ORM round-trip. Live Postgres integration runs in Phase 2.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import scf_db.models  # noqa: F401  (registers every table on Base.metadata)
from scf_contracts import RunStatus, WorkflowRun
from scf_db.base import Base
from scf_db.models import Page
from scf_workflow.exceptions import WorkflowRunNotFoundError
from scf_workflow.store import (
    InMemoryWorkflowStore,
    SqlAlchemyWorkflowStore,
    WorkflowStore,
)


def test_inmemory_store_satisfies_protocol() -> None:
    assert isinstance(InMemoryWorkflowStore(), WorkflowStore)


def test_inmemory_create_assigns_id() -> None:
    store = InMemoryWorkflowStore()
    created = store.create(WorkflowRun(task_id=uuid.uuid4()))
    assert created.id is not None


def test_inmemory_get_and_update_round_trip() -> None:
    store = InMemoryWorkflowStore()
    created = store.create(WorkflowRun(task_id=uuid.uuid4()))
    assert created.id is not None

    fetched = store.get(created.id)
    assert fetched.id == created.id

    fetched.current_state = "executing"
    fetched.status = RunStatus.RUNNING
    store.update(fetched)
    assert store.get(created.id).current_state == "executing"


def test_inmemory_isolation_no_shared_mutation() -> None:
    # Mutating a returned DTO must not leak into the store without update().
    store = InMemoryWorkflowStore()
    created = store.create(WorkflowRun(task_id=uuid.uuid4()))
    assert created.id is not None
    created.current_state = "tampered"
    assert store.get(created.id).current_state != "tampered"


def test_inmemory_get_missing_raises() -> None:
    with pytest.raises(WorkflowRunNotFoundError):
        InMemoryWorkflowStore().get(uuid.uuid4())


@pytest.fixture
def sqlite_session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    Base.metadata.drop_all(engine)
    engine.dispose()


def test_sqlalchemy_store_round_trip(sqlite_session: Session) -> None:
    workspace_id = uuid.uuid4()
    store = SqlAlchemyWorkflowStore(sqlite_session, workspace_id=workspace_id)
    assert isinstance(store, WorkflowStore)

    created = store.create(WorkflowRun(task_id=uuid.uuid4(), current_state="created"))
    assert created.id is not None

    fetched = store.get(created.id)
    assert fetched.task_id == created.task_id
    assert fetched.current_state == "created"

    fetched.current_state = "executing"
    fetched.status = RunStatus.RUNNING
    fetched.context = {"retry_count": 2}
    store.update(fetched)

    reloaded = store.get(created.id)
    assert reloaded.current_state == "executing"
    assert reloaded.status == RunStatus.RUNNING
    assert reloaded.context == {"retry_count": 2}


def test_sqlalchemy_get_missing_raises(sqlite_session: Session) -> None:
    store = SqlAlchemyWorkflowStore(sqlite_session, workspace_id=uuid.uuid4())
    with pytest.raises(WorkflowRunNotFoundError):
        store.get(uuid.uuid4())


def test_sqlalchemy_store_reads_only_its_workspace(sqlite_session: Session) -> None:
    """Ownership is the row's workspace: another workspace's run is missing."""
    mine = SqlAlchemyWorkflowStore(sqlite_session, workspace_id=uuid.uuid4())
    theirs = SqlAlchemyWorkflowStore(sqlite_session, workspace_id=uuid.uuid4())
    created = mine.create(WorkflowRun(task_id=uuid.uuid4(), current_state="created"))
    assert created.id is not None

    with pytest.raises(WorkflowRunNotFoundError):
        theirs.get(created.id)
    with pytest.raises(WorkflowRunNotFoundError):
        theirs.update(created)
    assert theirs.list_by_task(created.task_id) == []  # type: ignore[arg-type]


def test_sqlalchemy_store_writes_the_pinned_revision(sqlite_session: Session) -> None:
    from scf_db.models.runs import WorkflowRun as DbWorkflowRun

    store = SqlAlchemyWorkflowStore(sqlite_session, workspace_id=uuid.uuid4())
    revision = uuid.uuid4()
    pinned = store.create(
        WorkflowRun(
            task_id=uuid.uuid4(),
            current_state="created",
            context={"definition_revision_id": str(revision)},
        )
    )
    unpinned = store.create(WorkflowRun(task_id=uuid.uuid4(), current_state="created"))

    assert sqlite_session.get(DbWorkflowRun, pinned.id).definition_revision_id == revision  # type: ignore[union-attr]
    assert sqlite_session.get(DbWorkflowRun, unpinned.id).definition_revision_id is None  # type: ignore[union-attr]


def test_a_run_moves_its_task_on_the_board_unless_a_person_has(sqlite_session: Session) -> None:
    """#652: every move a workflow run makes, and none over a status a person set."""
    from scf_db.models import Project, Task, TaskStatus, Workspace

    ws, other = uuid.uuid4(), uuid.uuid4()
    sqlite_session.add(Workspace(id=ws, name="WS", slug="ws"))
    project = Project(workspace_id=ws, name="Core", key="CORE")
    sqlite_session.add(project)
    sqlite_session.flush()
    task = Task(workspace_id=ws, project_id=project.id, key="CORE-1", title="t")
    sqlite_session.add(task)
    sqlite_session.flush()
    store = SqlAlchemyWorkflowStore(sqlite_session, workspace_id=ws)

    def move(run: WorkflowRun, state: str, status: RunStatus) -> str:
        run.current_state, run.status = state, status
        store.update(run)
        return task.status.value

    run = store.create(WorkflowRun(task_id=task.id))
    assert task.status is TaskStatus.IN_PROGRESS
    running = RunStatus.RUNNING
    assert move(run, "needs_human_input", RunStatus.ESCALATED) == "blocked"
    assert move(run, "executing", running) == "in_progress"
    assert move(run, "pr_opened", running) == "in_review"
    assert move(run, "awaiting_review", running) == "in_review"
    assert move(run, "executing", running) == "in_progress"  # changes requested
    assert move(run, "awaiting_review", running) == "in_review"
    assert move(run, "merged", RunStatus.SUCCEEDED) == "done"

    store.create(WorkflowRun(task_id=task.id))
    assert task.status is TaskStatus.DONE  # a finished task is not reopened

    task.status = TaskStatus.READY_FOR_AGENT
    run = store.create(WorkflowRun(task_id=task.id))
    assert move(run, "executing", running) == "in_progress"
    task.status = TaskStatus.BACKLOG  # a person's
    assert move(run, "awaiting_review", running) == "backlog"
    assert move(run, "cancelled", RunStatus.CANCELLED) == "backlog"

    SqlAlchemyWorkflowStore(sqlite_session, workspace_id=other).create(WorkflowRun(task_id=task.id))
    assert task.status is TaskStatus.BACKLOG  # another workspace's run


def test_a_line_run_moves_its_task_by_its_status(sqlite_session: Session) -> None:
    from scf_db.models.enums import RunStatus as DbRunStatus
    from scf_db.task_board import board_status

    moves = {s.value: board_status(s, "build").value for s in DbRunStatus}
    assert moves == {
        "pending": "in_progress",
        "running": "in_progress",
        "succeeded": "in_review",
        "failed": "blocked",
        "escalated": "blocked",
        "cancelled": "ready",
    }


def test_a_run_that_stops_for_a_security_finding_pages_once(sqlite_session: Session) -> None:
    """#625: an urgent stop pages; any other waits in the inbox."""
    store = SqlAlchemyWorkflowStore(sqlite_session, workspace_id=uuid.uuid4())
    run = store.create(WorkflowRun(task_id=uuid.uuid4()))
    stop = {"to_state": "needs_human_input", "event": "checks_failed", "payload": {}}

    def stopped(*checks: str) -> list[Page]:
        failed = [{"id": check, "passed": False} for check in checks]
        run.context = {"transitions": [stop], "checks": [{"attempt": 1, "checks": failed}]}
        run.status = RunStatus.ESCALATED
        store.update(run)
        return list(sqlite_session.scalars(select(Page)))

    assert stopped("unit-tests") == []
    [page] = stopped("unit-tests", "secret_scan")
    assert (page.reason, page.key) == ("security_finding", f"run:{run.id}:1")
    assert stopped("secret_scan") == [page]

    run.context = {**run.context, "transitions": [stop, {"to_state": "executing"}]}
    run.status = RunStatus.RUNNING
    store.update(run)  # going on is not a stop
    assert list(sqlite_session.scalars(select(Page))) == [page]
