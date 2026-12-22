"""Outside development a repository-changing run is governed or refused (#277).

Owner decision 2026-11-15 (spec FR-005): when the durable engine is unavailable,
a production deployment refuses a repository-changing run; an ungoverned run is
allowed only in development, labelled as such.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_agent import AgentRunner
from scf_agent.testing import ScriptedModelClient, finish_response
from scf_api.db import get_db
from scf_api.main import create_app
from scf_api.routers.agent import get_agent_enqueue, get_agent_runner
from scf_api.settings import DURABLE_STORE_BACKENDS, get_settings
from scf_contracts import AgentObjective
from scf_db.models import AgentRun, Project, RepositoryConnection, Task
from scf_db.models.runs import WorkflowRun

#: conftest's test workspace.
TEST_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
REPO = "acme/widgets"


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    def _set(name: str) -> None:
        monkeypatch.setenv("SCF_ENVIRONMENT", name)
        if name == "production":
            # Production refuses in-memory stores at load (#366); the app's are already built.
            for store in DURABLE_STORE_BACKENDS:
                monkeypatch.setenv(f"SCF_{store.upper()}", "db")
            monkeypatch.setenv("SCF_SPEC_ROOT", "/srv/scf/specs")
        get_settings.cache_clear()

    yield _set
    get_settings.cache_clear()


@pytest.fixture
def enqueued() -> list[AgentObjective]:
    return []


@pytest.fixture
def client(
    authenticate_app: Callable[..., FastAPI],
    agent_session: Session,
    enqueued: list[AgentObjective],
) -> Iterator[TestClient]:
    app = create_app()
    authenticate_app(app)
    runner = AgentRunner(ScriptedModelClient(responses=[], default=finish_response("unused")))
    app.dependency_overrides[get_agent_runner] = lambda: runner
    app.dependency_overrides[get_db] = lambda: agent_session
    app.dependency_overrides[get_agent_enqueue] = lambda: enqueued.append
    with TestClient(app) as c:
        yield c


def _task(session: Session) -> Task:
    project = Project(workspace_id=TEST_WORKSPACE_ID, name="Core", key="CORE")
    session.add(project)
    session.flush()
    task = Task(workspace_id=TEST_WORKSPACE_ID, project_id=project.id, key="CORE-1", title="W")
    session.add(task)
    session.add(RepositoryConnection(workspace_id=TEST_WORKSPACE_ID, repo_id=REPO, name=REPO))
    session.commit()
    return task


def _body(task: Task, **extra: Any) -> dict[str, Any]:
    return {
        "objective": "Make widgets accessible",
        "task_id": str(task.id),
        "repo_targets": [{"repo": REPO}],
        **extra,
    }


def _nothing_ran(session: Session, enqueued: list[AgentObjective]) -> bool:
    return enqueued == [] and session.scalars(select(AgentRun)).all() == []


def test_production_without_the_durable_engine_refuses_a_repository_run(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    environment: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 2: the postgres_fsm backend in production refuses, naming why."""
    monkeypatch.setenv("WORKFLOW_ENGINE_BACKEND", "postgres_fsm")
    environment("production")
    task = _task(agent_session)

    resp = client.post("/agent/runs", json=_body(task))

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == ("ungoverned_run_refused: the durable engine is not selected")
    assert _nothing_ran(agent_session, enqueued)


def test_production_refuses_a_supervised_repository_run(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    environment: Callable[[str], None],
    fake_temporal: Any,
) -> None:
    """Criterion 4: a supervised run stays off the workflow, so production refuses it."""
    environment("production")
    task = _task(agent_session)

    resp = client.post("/agent/runs", json=_body(task, execution_mode="supervised_multi_agent"))

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "ungoverned_run_refused: supervised runs are not governed"
    assert _nothing_ran(agent_session, enqueued) and fake_temporal.started == []


def test_development_keeps_the_direct_path_for_a_supervised_run(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    environment: Callable[[str], None],
    fake_temporal: Any,
) -> None:
    """Criterion 4: in development a supervised run stays on its current path."""
    environment("development")
    task = _task(agent_session)

    resp = client.post("/agent/runs", json=_body(task, execution_mode="supervised_multi_agent"))

    assert resp.status_code == 202, resp.text
    assert resp.json()["workflow_run_id"] is None
    assert len(enqueued) == 1 and fake_temporal.started == []


def test_development_keeps_the_direct_path_without_the_durable_engine(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    environment: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 3: development with postgres_fsm runs as today (labelled downstream)."""
    monkeypatch.setenv("WORKFLOW_ENGINE_BACKEND", "postgres_fsm")
    environment("development")
    task = _task(agent_session)

    resp = client.post("/agent/runs", json=_body(task))

    assert resp.status_code == 202, resp.text
    assert len(enqueued) == 1


def test_production_still_runs_an_objective_that_changes_no_repository(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    environment: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WORKFLOW_ENGINE_BACKEND", "postgres_fsm")
    environment("production")

    resp = client.post("/agent/runs", json={"objective": "Summarise the open incidents"})

    assert resp.status_code == 202, resp.text
    assert len(enqueued) == 1


def test_a_durable_engine_that_cannot_be_reached_refuses_the_run(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    environment: Callable[[str], None],
    fake_temporal: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 2 (#277 review): a server that cannot be reached fails at connect,
    before any workflow run row exists; the run is still refused, never run directly."""
    from scf_api.services import workflow_engine as workflow_engine_module

    environment("production")
    task = _task(agent_session)

    async def unreachable(_settings: object = None) -> Any:
        raise ConnectionRefusedError("temporal:7233")

    monkeypatch.setattr(workflow_engine_module, "get_temporal_client", unreachable)

    resp = client.post("/agent/runs", json=_body(task))

    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == "durable_engine_unavailable"
    assert _nothing_ran(agent_session, enqueued)
    assert agent_session.scalars(select(WorkflowRun)).all() == []


def test_a_durable_engine_that_cannot_start_the_run_refuses_it(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    environment: Callable[[str], None],
    fake_temporal: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 2: Temporal selected but unreachable is a typed refusal, never the
    direct path."""
    environment("production")
    task = _task(agent_session)

    async def unreachable(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("connection refused")

    monkeypatch.setattr(fake_temporal, "start_workflow", unreachable)

    resp = client.post("/agent/runs", json=_body(task))

    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == "durable_engine_unavailable"
    assert _nothing_ran(agent_session, enqueued)
    [run] = agent_session.scalars(select(WorkflowRun)).all()
    assert run.status.value == "failed"  # a start that reached Temporal is recorded failed


# -- report runs (#649) ------------------------------------------------------------ #

REPORT = {"objective": "Measure it", "run_kind": "report", "repo_targets": [{"repo": REPO}]}


@pytest.mark.parametrize("backend", ["postgres_fsm", "temporal"])
def test_a_report_run_goes_straight_to_the_worker_in_production(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    environment: Callable[[str], None],
    fake_temporal: Any,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    """It changes no repository, so no workflow gate applies to it."""
    monkeypatch.setenv("WORKFLOW_ENGINE_BACKEND", backend)
    environment("production")
    _task(agent_session)

    resp = client.post("/agent/runs", json=REPORT)

    assert resp.status_code == 202, resp.text
    assert resp.json()["workflow_run_id"] is None
    [objective] = enqueued
    assert objective.run_kind == "report"
    assert fake_temporal.started == []
    [row] = agent_session.scalars(select(AgentRun)).all()
    assert row.inputs["run_kind"] == "report"


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        ({"tracker_ref": "github_issues:acme/widgets#1"}, "not a tracker_ref"),
        ({"task_id": str(uuid.uuid4())}, "task_id"),
        ({"repo_targets": []}, "exactly one repository"),
        ({"execution_mode": "supervised_multi_agent"}, "single_agent"),
        ({"repo_targets": [{"repo": "acme/unknown"}]}, "not connected"),
    ],
)
def test_a_report_run_the_api_cannot_honour_is_refused(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    environment: Callable[[str], None],
    extra: dict[str, Any],
    reason: str,
) -> None:
    environment("development")
    _task(agent_session)

    resp = client.post("/agent/runs", json={**REPORT, **extra})

    assert resp.status_code == 422, resp.text
    assert reason in resp.text
    assert _nothing_ran(agent_session, enqueued)


def test_a_report_run_reads_a_connected_repository_and_no_path_of_the_callers(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    environment: Callable[[str], None],
) -> None:
    environment("development")
    _task(agent_session)

    resp = client.post("/agent/runs", json={**REPORT, "context": {"repo_path": "/etc"}})

    assert resp.status_code == 202, resp.text
    assert "repo_path" not in enqueued[0].context


# -- a report run on a local checkout (#649) ---------------------------------------- #

LOCAL = {"objective": "Measure it", "run_kind": "report", "local_root": "sample"}


@pytest.fixture
def sync_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment: Callable[[str], None]
) -> Path:
    """The workspace's sync directory, holding the checkout ``sample``."""
    (tmp_path / "sync" / str(TEST_WORKSPACE_ID) / "sample").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.setenv("SCF_KNOWLEDGE_SYNC_ROOT", str(tmp_path / "sync"))
    environment("production")
    return tmp_path / "sync"


def test_a_report_run_on_a_local_checkout_goes_to_the_worker_with_no_repository(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    sync_dir: Path,
) -> None:
    resp = client.post("/agent/runs", json=LOCAL)

    assert resp.status_code == 202, resp.text
    [objective] = enqueued
    assert objective.local_root == "sample" and objective.repo_targets == []
    # The worker resolves the path itself; the API hands it none.
    assert "repo_path" not in objective.context


@pytest.mark.parametrize(
    ("extra", "code", "reason"),
    [
        ({"local_root": "../../elsewhere"}, 403, "outside the workspace's sync directory"),
        ({"local_root": "/etc"}, 403, "outside the workspace's sync directory"),
        ({"local_root": "missing"}, 422, "missing or not a directory"),
        ({"repo_targets": [{"repo": REPO}]}, 422, "exactly one repository"),
        ({"run_kind": "change"}, 422, "only a report run"),
    ],
)
def test_a_local_checkout_the_api_cannot_honour_is_refused(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    sync_dir: Path,
    extra: dict[str, Any],
    code: int,
    reason: str,
) -> None:
    resp = client.post("/agent/runs", json={**LOCAL, **extra})

    assert resp.status_code == code, resp.text
    assert reason in resp.text
    assert _nothing_ran(agent_session, enqueued)


def test_without_a_sync_directory_no_local_checkout_is_read(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    environment: Callable[[str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SCF_KNOWLEDGE_SYNC_ROOT", raising=False)
    environment("development")

    resp = client.post("/agent/runs", json=LOCAL)

    assert resp.status_code == 403, resp.text
    assert "SCF_KNOWLEDGE_SYNC_ROOT is unset" in resp.text
    assert _nothing_ran(agent_session, enqueued)
