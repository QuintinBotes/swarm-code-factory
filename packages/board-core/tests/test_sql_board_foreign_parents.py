"""The DB-backed board refuses another workspace's parents (PT-13, #336; hermetic, SQLite).

A board write that names a project, epic, sprint, milestone, task or assignee of
another workspace is refused exactly as one naming nothing, and changes nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_board import SqlAlchemyBoardService
from scf_board.exceptions import EntityNotFoundError
from scf_contracts import (
    BulkUpdate,
    EpicDTO,
    IncidentDTO,
    MilestoneDTO,
    SprintDTO,
    TaskDTO,
)
from scf_db.base import Base
from scf_db.models import Project, User, Workspace


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    Base.metadata.drop_all(engine)


def _workspace(factory: sessionmaker[Session], key: str) -> dict[str, Any]:
    """A workspace with one of each board parent, and its service."""
    ws, project, user = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with factory() as session:
        session.add(Workspace(id=ws, name=key, slug=f"{key}-{uuid.uuid4().hex[:8]}"))
        session.flush()
        session.add(Project(id=project, workspace_id=ws, name=key, key=key))
        session.add(User(id=user, workspace_id=ws, email=f"{key}@example.com"))
        session.commit()
    svc = SqlAlchemyBoardService(factory, ws)
    epic = svc.create_epic(EpicDTO(title="e", project_id=project)).id
    sprint = svc.create_sprint(SprintDTO(name="s", project_id=project)).id
    milestone = svc.create_milestone(MilestoneDTO(name="m", project_id=project)).id
    task = svc.create_task(TaskDTO(title="t", project_id=project)).id
    incident = svc.create_incident(IncidentDTO(title="i", project_id=project)).id
    return {
        "svc": svc,
        "project": project,
        "user": user,
        "epic": epic,
        "sprint": sprint,
        "milestone": milestone,
        "task": task,
        "incident": incident,
    }


Write = Callable[[dict[str, Any], uuid.UUID], object]


def _task_with(field: str) -> Write:
    def write(b: dict[str, Any], ref: uuid.UUID) -> object:
        return b["svc"].create_task(
            TaskDTO(title="x", **{"project_id": b["project"], field: ref})  # type: ignore[arg-type]
        )

    return write


def _task_update_with(field: str) -> Write:
    def write(b: dict[str, Any], ref: uuid.UUID) -> object:
        task = b["svc"].get_task(b["task"])
        return b["svc"].update_task(b["task"], task.model_copy(update={field: ref}))

    return write


def _update(kind: str, field: str = "project_id") -> Write:
    def write(b: dict[str, Any], ref: uuid.UUID) -> object:
        svc = b["svc"]
        current = getattr(svc, f"get_{kind}")(b[kind])
        value = [ref] if field == "task_ids" else ref
        return getattr(svc, f"update_{kind}")(b[kind], current.model_copy(update={field: value}))

    return write


#: (what B writes, the type of A's parent it names in that write)
WRITES: dict[str, tuple[Write, str]] = {
    **{f"create task {f}": (_task_with(f"{f}_id"), f) for f in ("epic", "sprint", "milestone")},
    "create task project": (_task_with("project_id"), "project"),
    "create task assignee": (_task_with("assignee_id"), "user"),
    **{
        f"update task {f}": (_task_update_with(f"{f}_id"), f)
        for f in ("project", "epic", "sprint", "milestone")
    },
    "update task assignee": (_task_update_with("assignee_id"), "user"),
    "bulk sprint": (
        lambda b, ref: b["svc"].bulk_update([BulkUpdate(task_id=b["task"], sprint_id=ref)]),
        "sprint",
    ),
    "bulk assignee": (
        lambda b, ref: b["svc"].bulk_update([BulkUpdate(task_id=b["task"], assignee_id=ref)]),
        "user",
    ),
    "create epic": (
        lambda b, ref: b["svc"].create_epic(EpicDTO(title="x", project_id=ref)),
        "project",
    ),
    "create sprint": (
        lambda b, ref: b["svc"].create_sprint(SprintDTO(name="x", project_id=ref)),
        "project",
    ),
    "create sprint task_ids": (
        lambda b, ref: b["svc"].create_sprint(
            SprintDTO(name="x", project_id=b["project"], task_ids=[ref])
        ),
        "task",
    ),
    "create milestone": (
        lambda b, ref: b["svc"].create_milestone(MilestoneDTO(name="x", project_id=ref)),
        "project",
    ),
    "create incident": (
        lambda b, ref: b["svc"].create_incident(IncidentDTO(title="x", project_id=ref)),
        "project",
    ),
    **{f"update {k}": (_update(k), "project") for k in ("epic", "sprint", "milestone", "incident")},
    "update sprint task_ids": (_update("sprint", "task_ids"), "task"),
}


def _snapshot(w: dict[str, Any]) -> list[object]:
    svc = w["svc"]
    lists = ("tasks", "epics", "sprints", "milestones", "incidents")
    return [getattr(svc, f"list_{kind}")() for kind in lists]


@pytest.mark.parametrize("name", WRITES)
def test_another_workspaces_parent_is_refused_as_nothing(
    factory: sessionmaker[Session], name: str
) -> None:
    a, b = _workspace(factory, "A"), _workspace(factory, "B")
    write, parent = WRITES[name]
    before = (_snapshot(a), _snapshot(b))

    with pytest.raises(EntityNotFoundError) as theirs:
        write(b, a[parent])
    nothing = uuid.uuid4()
    with pytest.raises(EntityNotFoundError) as none:
        write(b, nothing)

    assert str(theirs.value).replace(str(a[parent]), "<id>") == str(none.value).replace(
        str(nothing), "<id>"
    )
    assert (_snapshot(a), _snapshot(b)) == before


@pytest.mark.parametrize("name", WRITES)
def test_the_callers_own_parent_is_accepted(factory: sessionmaker[Session], name: str) -> None:
    b = _workspace(factory, "B")
    write, parent = WRITES[name]
    write(b, b[parent])
