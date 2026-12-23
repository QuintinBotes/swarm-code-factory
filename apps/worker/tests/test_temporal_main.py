"""HARD-11: cover the Temporal worker entrypoint (F25) without a live Temporal.

``temporal_main`` is a side-effecty process entrypoint. Its ``SessionPerCallStore``
runs against a real SQLite schema here; ``run``/``main`` wiring uses fakes.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import ClassVar

import pytest

import scf_worker.temporal_main as tm


class _FakeSession:
    def __init__(self) -> None:
        self.committed = 0

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *_a: object) -> bool:
        return False

    def commit(self) -> None:
        self.committed += 1


class _FakeStore:
    """Stand-in for SqlAlchemyWorkflowStore recording delegated calls."""

    last: ClassVar[dict[str, object]] = {}

    def __init__(self, session: object, workspace_id: uuid.UUID | None = None) -> None:
        self.session = session
        self.workspace_id = workspace_id

    def create(self, run: object) -> object:
        _FakeStore.last["create"] = run
        return run

    def get(self, run_id: uuid.UUID) -> str:
        _FakeStore.last["get"] = run_id
        return f"run-{run_id}"

    def update(self, run: object) -> object:
        _FakeStore.last["update"] = run
        return run

    def find_active_by_task(self, task_id: uuid.UUID) -> None:
        _FakeStore.last["find"] = task_id
        return None

    def list_by_task(self, task_id: uuid.UUID) -> list[object]:
        _FakeStore.last["list"] = task_id
        return []


@pytest.fixture
def patched_store(monkeypatch: pytest.MonkeyPatch) -> type[_FakeStore]:
    monkeypatch.setattr(tm, "SqlAlchemyWorkflowStore", _FakeStore)
    return _FakeStore


def test_session_per_call_store_reads_and_updates_runs_in_their_workspace() -> None:
    """A real schema, not a fake store: the worker must find a run the API
    created in a workspace (the fake hid exactly this bug once)."""
    from sqlalchemy import StaticPool, create_engine
    from sqlalchemy.orm import Session, sessionmaker

    from scf_contracts import RunStatus, WorkflowRun
    from scf_db.base import Base
    from scf_db.models import Project, Task, Workspace
    from scf_workflow import WorkflowRunNotFoundError
    from scf_workflow.store import SqlAlchemyWorkflowStore
    from scf_workflow.temporal.payloads import StationVisitRecord

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    ws = uuid.uuid4()
    with factory() as s:
        s.add(Workspace(id=ws, name="WS", slug="ws"))
        s.flush()
        project = Project(workspace_id=ws, name="Core", key="CORE")
        s.add(project)
        s.flush()
        task = Task(workspace_id=ws, project_id=project.id, key="CORE-1", title="t")
        s.add(task)
        s.flush()
        run = SqlAlchemyWorkflowStore(s, workspace_id=ws).create(
            WorkflowRun(
                task_id=task.id,
                workflow_name="default_feature",
                current_state="created",
                status=RunStatus.RUNNING,
            )
        )
        s.commit()
    assert run.id is not None

    store = tm.SessionPerCallStore(factory)
    fetched = store.get(run.id)
    fetched.context["transitions"] = [{"sequence": 1}]
    store.update(fetched)
    assert store.get(run.id).context["transitions"] == [{"sequence": 1}]
    visit = StationVisitRecord(run.id, ws, uuid.uuid4(), "plan", 1, "agent", "running")
    store.save_station_visit(visit)  # committed: the next call reads it in a new session
    assert store.list_station_visits(run.id) == [visit]
    with pytest.raises(WorkflowRunNotFoundError):
        store.get(uuid.uuid4())
    for call in (
        lambda: store.create(fetched),
        lambda: store.find_active_by_task(task.id),
        lambda: store.list_by_task(task.id),
    ):
        with pytest.raises(NotImplementedError):
            call()
    engine.dispose()


def test_build_activities_uses_session_per_call_store(
    patched_store: type[_FakeStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    def factory() -> _FakeSession:
        return _FakeSession()

    activities = tm.build_activities(factory)  # type: ignore[arg-type]
    assert activities is not None
    assert isinstance(activities.store, tm.SessionPerCallStore)


def test_build_activities_default_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    called = {"n": 0}

    def _fake_factory() -> object:
        called["n"] += 1
        return object()

    monkeypatch.setattr(tm, "create_session_factory", lambda: _fake_factory)
    monkeypatch.setattr(tm, "SqlAlchemyWorkflowStore", _FakeStore)
    activities = tm.build_activities()
    assert activities is not None


class _Cluster:
    """Temporal namespaces that exist; ``connect`` returns a client for one of them."""

    def __init__(self, *namespaces: str) -> None:
        self.namespaces = set(namespaces)

    async def connect(self, settings: tm.TemporalSettings) -> object:
        from temporalio.service import RPCError, RPCStatusCode

        async def describe_namespace(request: object) -> None:
            if request.namespace not in self.namespaces:  # type: ignore[attr-defined]
                raise RPCError("namespace not found", RPCStatusCode.NOT_FOUND, b"")

        return SimpleNamespace(
            namespace=settings.temporal_namespace,
            workflow_service=SimpleNamespace(describe_namespace=describe_namespace),
        )


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """The workers ``build_workers`` asks for: client namespace and arguments."""
    workers: list[dict[str, object]] = []

    def build(client: SimpleNamespace, _activities: object, **kw: object) -> dict[str, object]:
        workers.append({"namespace": client.namespace, **kw})
        return workers[-1]

    monkeypatch.setattr(tm, "build_temporal_worker", build)
    return workers


def _settings(**env: str) -> tm.TemporalSettings:
    return tm.TemporalSettings(_env_file=None, **env)  # type: ignore[call-arg]


async def test_a_new_install_runs_one_worker_on_the_new_names(
    built: list[dict[str, object]],
) -> None:
    await tm.build_workers(_settings(), "activities", _Cluster("scf").connect)  # type: ignore[arg-type]
    assert built == [{"namespace": "scf", "task_queue": "scf-feature", "legacy": False}]


async def test_an_upgraded_install_also_drains_the_old_namespace(
    built: list[dict[str, object]],
) -> None:
    await tm.build_workers(_settings(), "activities", _Cluster("scf", "forge").connect)  # type: ignore[arg-type]
    assert built == [
        {"namespace": "scf", "task_queue": "scf-feature", "legacy": False},
        {"namespace": "forge", "task_queue": "forge-feature", "current": False, "legacy": True},
    ]


async def test_an_install_that_kept_the_old_names_registers_both_type_names(
    built: list[dict[str, object]],
) -> None:
    kept = _settings(temporal_namespace="forge", temporal_task_queue="forge-feature")
    await tm.build_workers(kept, "activities", _Cluster("forge").connect)  # type: ignore[arg-type]
    assert built == [{"namespace": "forge", "task_queue": "forge-feature", "legacy": True}]


async def test_an_empty_legacy_namespace_stops_the_drain(
    built: list[dict[str, object]],
) -> None:
    drained = _settings(temporal_legacy_namespace="")
    await tm.build_workers(drained, "activities", _Cluster("scf", "forge").connect)  # type: ignore[arg-type]
    assert built == [{"namespace": "scf", "task_queue": "scf-feature", "legacy": False}]


async def test_run_runs_every_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []

    class _FakeWorker:
        def __init__(self, name: str) -> None:
            self.name = name

        async def run(self) -> None:
            ran.append(self.name)

    async def _workers(*_a: object, **_k: object) -> list[_FakeWorker]:
        return [_FakeWorker("scf"), _FakeWorker("forge")]

    monkeypatch.setattr(tm, "build_activities", lambda: "activities")
    monkeypatch.setattr(tm, "build_workers", _workers)

    await tm.run(_settings())
    assert sorted(ran) == ["forge", "scf"]


def test_main_invokes_run(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    async def _fake_run(settings: object = None) -> None:
        calls["n"] += 1

    monkeypatch.setattr(tm, "run", _fake_run)
    swept: list[int] = []
    monkeypatch.setattr(tm, "start_sweeping", lambda: swept.append(1))
    tm.main()
    assert calls["n"] == 1
    assert swept == [1]  # its disk is not the Celery worker's (#949)
