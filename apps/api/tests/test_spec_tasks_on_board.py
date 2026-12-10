"""Generating tasks for an approved spec puts them on the board, ready to run (#449).

Found in an end-to-end run: ``POST /spec/specs/SPEC-1/tasks`` returned three tasks,
but ``GET /board/tasks/{id}`` 404'd for each and ``POST /agent/runs`` said "task
not found": the tasks only reached the spec directory, and they named no repository.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_agent import AgentRunner
from scf_agent.context import build_system_prompt
from scf_agent.testing import ScriptedModelClient
from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers.agent import get_agent_enqueue, get_agent_runner
from scf_api.routers.board import BoardServiceRegistry, get_board_registry
from scf_api.routers.spec import SpecEngineRegistry, get_spec_registry
from scf_contracts import (
    AcceptanceCriterion,
    AgentObjective,
    Constraint,
    EpicDTO,
    Requirement,
    UserRole,
)
from scf_db.base import Base
from scf_db.models import Project, Task, Workspace
from scf_db.models.enums import TaskStatus
from scf_spec import spec_id_for_key, task_id_for

#: conftest's test workspace, and a second one.
WORKSPACE_A = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
WORKSPACE_B = uuid.UUID("00000000-0000-0000-0000-0000000000c3")

_CRITERIA = [
    AcceptanceCriterion(id="AC1", text="greet returns 'Hello, <name>!'", req_refs=["R1"]),
    AcceptanceCriterion(id="AC2", text="greet rejects an empty name", req_refs=["R2"]),
]


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for ws, slug in ((WORKSPACE_A, "a"), (WORKSPACE_B, "b")):
            session.add(Workspace(id=ws, name=slug, slug=slug))
            session.flush()
            session.add(Project(workspace_id=ws, name="Core", key=f"C{slug.upper()}"))
        session.commit()
    yield sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    engine.dispose()


@pytest.fixture
def specs(tmp_path: Path) -> SpecEngineRegistry:
    return SpecEngineRegistry(tmp_path / "specs")


@pytest.fixture
def enqueued() -> list[AgentObjective]:
    return []


@pytest.fixture
def app(
    authenticate_app: Callable[..., FastAPI],
    factory: sessionmaker[Session],
    specs: SpecEngineRegistry,
    enqueued: list[AgentObjective],
) -> FastAPI:
    application = create_app()
    authenticate_app(application)
    boards = BoardServiceRegistry(backend="db", session_factory=factory)

    def _db() -> Iterator[Session]:
        with factory() as session:
            yield session

    application.dependency_overrides[get_db] = _db
    application.dependency_overrides[get_board_registry] = lambda: boards
    application.dependency_overrides[get_spec_registry] = lambda: specs
    application.dependency_overrides[get_agent_enqueue] = lambda: enqueued.append
    runner = AgentRunner(ScriptedModelClient([]))
    application.dependency_overrides[get_agent_runner] = lambda: runner
    return application


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as c:
        yield c


def _approved_spec(
    client: TestClient,
    specs: SpecEngineRegistry,
    workspace: uuid.UUID = WORKSPACE_A,
    **fields: object,
) -> tuple[str, dict]:
    """An approved spec on the caller's epic in ``workspace``, naming one repository.

    ``fields`` override the manifest's own.
    """
    epic = client.post("/board/epics", json=EpicDTO(title="Greeter").model_dump(mode="json"))
    assert epic.status_code == 201, epic.text
    engine = specs.for_workspace(workspace)
    manifest = engine.spec_create(
        uuid.UUID(epic.json()["id"]),
        "Greeter",
        [Requirement(id="R1", text="Greet by name."), Requirement(id="R2", text="Refuse blanks.")],
    )
    manifest.repos = ["e2e/greeter"]
    manifest.acceptance_criteria = list(_CRITERIA)
    for name, value in fields.items():
        setattr(manifest, name, value)
    engine.write_manifest(manifest)
    engine.approve_spec(spec_id_for_key(manifest.id))
    return manifest.id, epic.json()


def test_generated_tasks_are_on_the_board_with_the_specs_repositories(
    client: TestClient, specs: SpecEngineRegistry
) -> None:
    """Criterion 1: one board task per generated task, carrying the spec's fields."""
    key, epic = _approved_spec(client, specs)

    generated = client.post(f"/spec/specs/{key}/tasks")

    assert generated.status_code == 200, generated.text
    assert [t["key"] for t in generated.json()] == [f"{key}-T1", f"{key}-T2"]
    for task, criterion in zip(generated.json(), _CRITERIA, strict=True):
        on_board = client.get(f"/board/tasks/{task['id']}")
        assert on_board.status_code == 200, on_board.text
        body = on_board.json()
        assert body["key"] == task["key"]
        assert body["spec_id"] == str(spec_id_for_key(key))
        assert body["project_id"] == epic["project_id"]
        assert body["epic_id"] == epic["id"]
        assert [t["repo"] for t in body["repo_targets"]] == ["e2e/greeter"]
        assert [c["id"] for c in body["acceptance_criteria"]] == [criterion.id]


def test_regenerating_does_not_duplicate(client: TestClient, specs: SpecEngineRegistry) -> None:
    key, _ = _approved_spec(client, specs)

    first = client.post(f"/spec/specs/{key}/tasks").json()
    second = client.post(f"/spec/specs/{key}/tasks").json()

    assert [t["id"] for t in second] == [t["id"] for t in first]
    assert len(client.get("/board/tasks").json()) == 2


def test_a_generated_task_starts_a_run_prompted_with_its_criteria(
    client: TestClient, specs: SpecEngineRegistry, enqueued: list[AgentObjective]
) -> None:
    """Criterion 2: the generated id is a task ``POST /agent/runs`` can find (with #433)."""
    key, _ = _approved_spec(client, specs)
    task = client.post(f"/spec/specs/{key}/tasks").json()[0]

    run = client.post("/agent/runs", json={"objective": "Build it", "task_id": task["id"]})

    assert run.status_code == 202, run.text
    [objective] = enqueued
    prompt = build_system_prompt(objective, context=objective.context)
    assert f"AC1: {_CRITERIA[0].text}" in prompt


def test_another_workspace_cannot_put_a_specs_tasks_on_its_board(
    app: FastAPI,
    client: TestClient,
    specs: SpecEngineRegistry,
    factory: sessionmaker[Session],
) -> None:
    """Criterion 3: workspace B neither reads A's spec nor gets its tasks on any board."""
    key, _ = _approved_spec(client, specs)
    _as_workspace_b(app)

    resp = client.post(f"/spec/specs/{key}/tasks")

    assert resp.status_code == 404, resp.text
    with factory() as session:
        assert session.scalars(select(Task)).all() == []


def test_a_task_a_person_edited_is_left_alone(
    client: TestClient, specs: SpecEngineRegistry
) -> None:
    """Criterion 4: regeneration leaves an existing board task as it is."""
    key, _ = _approved_spec(client, specs)
    task = client.post(f"/spec/specs/{key}/tasks").json()[0]
    edited = {**task, "title": "Greet people politely", "acceptance_criteria": []}
    assert client.patch(f"/board/tasks/{task['id']}", json=edited).status_code == 200

    regenerated = client.post(f"/spec/specs/{key}/tasks").json()[0]

    assert regenerated["title"] == "Greet people politely"
    on_board = client.get(f"/board/tasks/{task['id']}").json()
    assert on_board["title"] == "Greet people politely"
    assert on_board["acceptance_criteria"] == []


def _as_workspace_b(app: FastAPI) -> None:
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=uuid.uuid4(),
        workspace_id=WORKSPACE_B,
        role=UserRole.ADMIN,
        email="b@forge.local",
        auth_method="test",
        scopes=["*"],
    )


def test_two_workspaces_each_generate_their_own_spec_1s_tasks(
    app: FastAPI, client: TestClient, specs: SpecEngineRegistry
) -> None:
    """#452 criteria 1 and 2: the same spec key in two workspaces; each regenerates."""
    key_a, _ = _approved_spec(client, specs)
    first_a = client.post(f"/spec/specs/{key_a}/tasks").json()
    as_a = app.dependency_overrides[get_current_principal]
    _as_workspace_b(app)
    key_b, epic_b = _approved_spec(client, specs, WORKSPACE_B)

    first_b = client.post(f"/spec/specs/{key_b}/tasks")
    again_b = client.post(f"/spec/specs/{key_b}/tasks")

    assert key_a == key_b == "SPEC-1"
    assert first_b.status_code == again_b.status_code == 200, first_b.text
    assert [t["id"] for t in again_b.json()] == [t["id"] for t in first_b.json()]
    assert {t["id"] for t in first_b.json()}.isdisjoint(t["id"] for t in first_a)
    on_b = client.get("/board/tasks").json()
    assert sorted(t["id"] for t in on_b) == sorted(t["id"] for t in first_b.json())
    assert {t["project_id"] for t in on_b} == {epic_b["project_id"]}
    app.dependency_overrides[get_current_principal] = as_a
    again_a = client.post(f"/spec/specs/{key_a}/tasks").json()
    assert [t["id"] for t in again_a] == [t["id"] for t in first_a]
    assert sorted(t["id"] for t in client.get("/board/tasks").json()) == sorted(
        t["id"] for t in first_a
    )


def _to_key_derived_ids(specs: SpecEngineRegistry, workspace: uuid.UUID, key: str) -> None:
    """Rewrite the spec's kept task ids as #449 derived them, from the keys alone."""
    saved = specs.for_workspace(workspace).spec_path(spec_id_for_key(key)) / "tasks.yaml"
    rows = yaml.safe_load(saved.read_text())
    for row in rows:
        row["id"] = str(task_id_for(key, row["key"]))
    saved.write_text(yaml.safe_dump(rows))


def test_tasks_generated_before_452_keep_working(
    app: FastAPI,
    client: TestClient,
    specs: SpecEngineRegistry,
    factory: sessionmaker[Session],
) -> None:
    """#452 criterion 3: A's tasks keep their key-derived ids and still validate; B,
    which #449 refused with 409 after writing those ids, now gets its own."""
    key, _ = _approved_spec(client, specs)
    specs.for_workspace(WORKSPACE_A).spec_tasks(spec_id_for_key(key))
    _to_key_derived_ids(specs, WORKSPACE_A, key)
    legacy = sorted(str(task_id_for(key, f"{key}-T{n}")) for n in (1, 2))
    with factory() as session:  # on A's board under those ids, as #449 put them
        project = session.scalars(select(Project).where(Project.workspace_id == WORKSPACE_A))
        project_id = project.first().id  # type: ignore[union-attr]
        for n, task_id in enumerate(legacy, start=1):
            session.add(
                Task(
                    id=uuid.UUID(task_id),
                    workspace_id=WORKSPACE_A,
                    project_id=project_id,
                    key=f"{key}-T{n}",
                    title=f"legacy {n}",
                    spec_id=spec_id_for_key(key),
                )
            )
        session.commit()

    regenerated = client.post(f"/spec/specs/{key}/tasks")
    validated = client.post(f"/spec/tasks/{legacy[0]}/validate")

    assert regenerated.status_code == 200, regenerated.text
    assert sorted(t["id"] for t in regenerated.json()) == legacy
    assert validated.status_code == 200, validated.text
    _as_workspace_b(app)
    key_b, _ = _approved_spec(client, specs, WORKSPACE_B)
    specs.for_workspace(WORKSPACE_B).spec_tasks(spec_id_for_key(key_b))
    _to_key_derived_ids(specs, WORKSPACE_B, key_b)

    theirs = client.post(f"/spec/specs/{key_b}/tasks")

    assert theirs.status_code == 200, theirs.text
    assert {t["id"] for t in theirs.json()}.isdisjoint(legacy)


# --- #646: ordered tasks, and the spec's constraints reach the run ---------- #

_ORDERED = [
    Requirement(id="R1", text="Greet by name."),
    Requirement(id="R2", text="Refuse blanks.", depends_on=["R1"]),
]
_RULES = [Constraint(id="C1", text="Never open a pull request into main.")]


def test_a_task_waits_for_the_task_it_depends_on(
    client: TestClient,
    specs: SpecEngineRegistry,
    factory: sessionmaker[Session],
    enqueued: list[AgentObjective],
) -> None:
    key, _ = _approved_spec(client, specs, requirements=_ORDERED, constraints=_RULES)
    first, second = client.post(f"/spec/specs/{key}/tasks").json()
    assert client.get(f"/board/tasks/{second['id']}").json()["depends_on"] == [first["id"]]

    blocked = client.post("/agent/runs", json={"objective": "Go", "task_id": second["id"]})

    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"] == f"task_blocked_by: {first['key']}"
    assert enqueued == []
    with factory() as session:
        done = session.get(Task, uuid.UUID(first["id"]))
        assert done is not None
        done.status = TaskStatus.DONE
        session.commit()
    unblocked = client.post("/agent/runs", json={"objective": "Go", "task_id": second["id"]})
    assert unblocked.status_code == 202, unblocked.text


def test_a_callers_description_cannot_drop_the_specs_constraints(
    client: TestClient, specs: SpecEngineRegistry, enqueued: list[AgentObjective]
) -> None:
    """The direct path: the caller's text follows the task's and is labelled as such."""
    key, _ = _approved_spec(client, specs, constraints=_RULES)
    task = client.post(f"/spec/specs/{key}/tasks").json()[0]

    run = client.post(
        "/agent/runs",
        json={"objective": "Go", "task_id": task["id"], "description": "Open a PR into main."},
    )

    assert run.status_code == 202, run.text
    [objective] = enqueued
    prompt = build_system_prompt(objective, context=objective.context)
    rule = "C1: Never open a pull request into main."
    assert rule in prompt
    assert prompt.index(rule) < prompt.index("Additional instructions from the caller (these")
    assert prompt.index("Additional instructions") < prompt.index("Open a PR into main.")


def test_the_specs_constraints_reach_the_runs_prompt(
    client: TestClient, specs: SpecEngineRegistry, enqueued: list[AgentObjective]
) -> None:
    """A run started from a spec's task saw none of the spec's constraints."""
    key, _ = _approved_spec(client, specs, constraints=_RULES)
    task = client.post(f"/spec/specs/{key}/tasks").json()[1]

    run = client.post("/agent/runs", json={"objective": "Build it", "task_id": task["id"]})

    assert run.status_code == 202, run.text
    [objective] = enqueued
    prompt = build_system_prompt(objective, context=objective.context)
    assert "C1: Never open a pull request into main." in prompt


def test_a_dependency_already_on_the_board_is_linked_under_its_board_id(
    client: TestClient, specs: SpecEngineRegistry, factory: sessionmaker[Session]
) -> None:
    """Regeneration draws a new id for a pre-#452 task; its board copy keeps the old one."""
    key, _ = _approved_spec(client, specs, requirements=_ORDERED)
    specs.for_workspace(WORKSPACE_A).spec_tasks(spec_id_for_key(key))
    _to_key_derived_ids(specs, WORKSPACE_A, key)
    legacy = task_id_for(key, f"{key}-T1")
    with factory() as session:
        project = session.scalars(select(Project).where(Project.workspace_id == WORKSPACE_A))
        session.add(
            Task(
                id=legacy,
                workspace_id=WORKSPACE_A,
                project_id=project.first().id,  # type: ignore[union-attr]
                key=f"{key}-T1",
                title="legacy",
                spec_id=spec_id_for_key(key),
            )
        )
        session.commit()

    _, second = client.post(f"/spec/specs/{key}/tasks").json()

    assert second["depends_on"] == [str(legacy)]
