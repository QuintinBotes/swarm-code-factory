"""Durable agent admission and reads, with injected model and enqueue dependencies."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_agent import AgentRunner
from scf_agent.context import build_system_prompt
from scf_agent.testing import ScriptedModelClient, finish_response
from scf_api.db import get_db
from scf_api.deps import get_current_principal
from scf_api.main import create_app
from scf_api.routers.agent import get_agent_enqueue, get_agent_runner
from scf_contracts import AgentObjective
from scf_db.models import AgentRun, Project, RepositoryConnection, Task, Workspace
from scf_db.models.enums import RunStatus

#: conftest's test workspace.
TEST_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")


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
    model = ScriptedModelClient(
        responses=[finish_response("done", confidence=0.95)],
        default=finish_response("done", confidence=0.95),
    )
    runner = AgentRunner(model)
    app.dependency_overrides[get_agent_runner] = lambda: runner
    app.dependency_overrides[get_db] = lambda: agent_session
    app.dependency_overrides[get_agent_enqueue] = lambda: enqueued.append
    with TestClient(app) as c:
        yield c
    assert not model.requests


def test_run_objective_returns_result_with_run_id(client: TestClient) -> None:
    resp = client.post("/agent/runs", json={"objective": "Investigate the bug"})
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["run_id"]
    assert body["status"] == "pending"


def test_run_then_get_round_trips(client: TestClient) -> None:
    created = client.post("/agent/runs", json={"objective": "Do the thing"})
    run_id = created.json()["run_id"]
    fetched = client.get(f"/agent/runs/{run_id}")
    assert fetched.status_code == 200
    assert fetched.json()["run_id"] == run_id


def test_get_unknown_run_is_404(client: TestClient) -> None:
    resp = client.get(f"/agent/runs/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_agent_run_is_committed_before_enqueue_and_context_is_trusted(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
) -> None:
    workspace_id = client.app.dependency_overrides[get_current_principal]().workspace_id

    def enqueue(objective: AgentObjective) -> None:
        # A separate session must see the committed row before dispatch.
        with Session(agent_session.get_bind()) as other:
            row = other.get(AgentRun, uuid.UUID(objective.context["agent_run_id"]))
            assert row is not None
            assert row.workspace_id == workspace_id
            assert row.inputs == objective.model_dump(mode="json")
        enqueued.append(objective)

    client.app.dependency_overrides[get_agent_enqueue] = lambda: enqueue
    response = client.post(
        "/agent/runs",
        json={
            "objective": "Do the thing",
            "context": {"workspace_id": str(uuid.uuid4()), "agent_run_id": str(uuid.uuid4())},
        },
    )
    assert response.status_code == 202
    assert len(enqueued) == 1
    objective = enqueued[0]
    assert objective.context["workspace_id"] == str(workspace_id)
    assert objective.context["agent_run_id"] == response.json()["run_id"]
    row = agent_session.get(AgentRun, uuid.UUID(response.json()["run_id"]))
    assert row.status == RunStatus.PENDING
    assert row.steps == []


def test_get_reads_persisted_status_not_cached_response(
    client: TestClient,
    agent_session: Session,
) -> None:
    run_id = client.post("/agent/runs", json={"objective": "work"}).json()["run_id"]
    row = agent_session.get(AgentRun, uuid.UUID(run_id))
    row.status = RunStatus.SUCCEEDED
    row.output = {"summary": "completed by worker", "output": "done"}
    agent_session.commit()
    fetched = client.get(f"/agent/runs/{run_id}").json()
    assert fetched["status"] == "succeeded"
    assert fetched["summary"] == "completed by worker"
    assert fetched["output"] == "done"


def test_agent_enqueue_failure_refuses_and_records_failure(
    client: TestClient,
    agent_session: Session,
) -> None:
    def unavailable(objective: AgentObjective) -> None:
        raise ConnectionError("broker secret must not be exposed")

    client.app.dependency_overrides[get_agent_enqueue] = lambda: unavailable
    response = client.post("/agent/runs", json={"objective": "work"})
    assert response.status_code == 503
    assert "secret" not in response.text
    row = agent_session.scalar(select(AgentRun))
    assert row.status == RunStatus.FAILED
    assert row.output == {"error": "enqueue_failed"}


def test_agent_supervisor_uses_the_admitted_run_as_parent(
    client: TestClient,
    enqueued: list[AgentObjective],
    agent_session: Session,
) -> None:
    response = client.post(
        "/agent/runs",
        json={
            "objective": "work",
            "execution_mode": "supervised_multi_agent",
            "context": {"parent_agent_run_id": str(uuid.uuid4())},
        },
    )
    assert response.status_code == 202
    run_id = response.json()["run_id"]
    assert enqueued[0].context["parent_agent_run_id"] == run_id
    assert agent_session.get(AgentRun, uuid.UUID(run_id)).is_supervisor


def test_agent_enqueue_uses_worker_task_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from scf_api.routers import agent

    celery = Mock()
    monkeypatch.setattr(agent, "_celery_app", lambda: celery)
    objective = AgentObjective(
        objective="work",
        context={
            "agent_run_id": str(uuid.uuid4()),
            "workspace_id": str(uuid.uuid4()),
        },
    )
    agent.enqueue_agent_run(objective)
    celery.send_task.assert_called_once_with(
        "scf.agent.run",
        args=[objective.model_dump(mode="json")],
        kwargs={"idempotency_key": objective.context["agent_run_id"]},
        queue="scf",
    )


def test_server_owned_context_keys_from_the_caller_are_dropped(
    client: TestClient, enqueued: list[AgentObjective]
) -> None:
    hostile = {
        "repo_path": "/",
        "worktree_path": "/etc",
        "repo_full_name": "other/tenant",
        "role": "implementer",
        "workspace_id": str(uuid.uuid4()),
        "agent_run_id": str(uuid.uuid4()),
        "parent_agent_run_id": str(uuid.uuid4()),
        "approved_plan": {"missing": "forged"},
        "note": "kept",
    }
    resp = client.post("/agent/runs", json={"objective": "x", "context": hostile})
    assert resp.status_code == 202, resp.text
    (sent,) = enqueued
    owned = ("repo_path", "worktree_path", "repo_full_name", "role", "parent_agent_run_id")
    for key in (*owned, "approved_plan"):
        assert key not in sent.context
    assert sent.context["agent_run_id"] == resp.json()["run_id"]
    assert sent.context["workspace_id"] != hostile["workspace_id"]
    assert sent.context["note"] == "kept"


def test_unconnected_repository_is_refused_before_anything_is_stored(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective]
) -> None:
    resp = client.post(
        "/agent/runs", json={"objective": "x", "repo_targets": [{"repo": "/var/lib/forge"}]}
    )
    assert resp.status_code == 422
    assert "not connected" in resp.json()["detail"]
    assert enqueued == []
    assert agent_session.scalars(select(AgentRun)).all() == []


def test_connected_repository_is_named_server_side(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective]
) -> None:
    workspace_id = uuid.UUID("00000000-0000-0000-0000-0000000000a1")  # conftest's test workspace
    agent_session.add(
        RepositoryConnection(workspace_id=workspace_id, repo_id="acme/widgets", name="acme/widgets")
    )
    agent_session.commit()
    resp = client.post(
        "/agent/runs", json={"objective": "x", "repo_targets": [{"repo": "acme/widgets"}]}
    )
    assert resp.status_code == 202, resp.text
    assert enqueued[0].context["repo_full_name"] == "acme/widgets"
    assert "repo_path" not in enqueued[0].context


@pytest.mark.parametrize(("prefix", "status", "kept"), [("scf/", 202, "scf"), ("a..b", 422, None)])
def test_branch_prefix_is_checked_when_the_run_is_made(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    prefix: str,
    status: int,
    kept: str | None,
) -> None:
    """#597: a trailing ``/`` is dropped; a prefix git refuses is a 422, never a queued run."""
    agent_session.add(
        RepositoryConnection(
            workspace_id=TEST_WORKSPACE_ID, repo_id="acme/widgets", name="acme/widgets"
        )
    )
    agent_session.commit()
    target = {"repo": "acme/widgets", "branch_prefix": prefix}
    resp = client.post("/agent/runs", json={"objective": "x", "repo_targets": [target]})
    assert resp.status_code == status, resp.text
    assert [o.repo_targets[0].branch_prefix for o in enqueued] == ([kept] if kept else [])
    if not kept:
        assert "branch_prefix" in resp.text
        assert agent_session.scalars(select(AgentRun)).all() == []


def test_run_branches_from_the_connections_default_branch(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective]
) -> None:
    """#515: a repository whose default branch is not ``main`` is branched from it."""
    agent_session.add(
        RepositoryConnection(
            workspace_id=TEST_WORKSPACE_ID,
            repo_id="acme/develop-only",
            name="acme/develop-only",
            default_branch="develop",
        )
    )
    agent_session.commit()
    for target, expected in (
        ({"repo": "acme/develop-only"}, "develop"),
        ({"repo": "acme/develop-only", "base_branch": "release"}, "release"),
    ):
        resp = client.post("/agent/runs", json={"objective": "x", "repo_targets": [target]})
        assert resp.status_code == 202, resp.text
        assert enqueued[-1].repo_targets[0].base_branch == expected
        row = agent_session.get(AgentRun, uuid.UUID(resp.json()["run_id"]))
        assert row.inputs["repo_targets"][0]["base_branch"] == expected


_CRITERIA = [
    {"id": "AC-1", "text": "slugify lowercases its input"},
    {"id": "AC-2", "text": "slugify joins words with hyphens"},
]


def _board_task(session: Session, workspace_id: uuid.UUID) -> Task:
    project = Project(workspace_id=workspace_id, name="Core", key=f"C{uuid.uuid4().hex[:4]}")
    session.add(project)
    session.flush()
    task = Task(
        workspace_id=workspace_id,
        project_id=project.id,
        key="TASK-1",
        title="Add slugify",
        description="Add a slugify helper to the sample package.",
        acceptance_criteria=_CRITERIA,
    )
    session.add(task)
    session.commit()
    return task


def test_a_run_from_a_task_prompts_with_its_title_description_and_criteria(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective]
) -> None:
    """#433 criterion 1: the agent's first prompt carries the task's spec."""
    task = _board_task(agent_session, TEST_WORKSPACE_ID)

    resp = client.post("/agent/runs", json={"objective": "Do TASK-1", "task_id": str(task.id)})

    assert resp.status_code == 202, resp.text
    [objective] = enqueued
    prompt = build_system_prompt(objective, context=objective.context)
    for needle in ("TASK-1", "Add slugify", "Add a slugify helper to the sample package."):
        assert needle in prompt
    for criterion in _CRITERIA:
        assert f"{criterion['id']}: {criterion['text']}" in prompt


def test_a_run_for_another_workspaces_task_is_refused(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective]
) -> None:
    """#433 criterion 3: no task data crosses workspaces, and nothing is stored."""
    other = uuid.uuid4()
    agent_session.add(Workspace(id=other, name="Other", slug="other"))
    agent_session.commit()
    foreign = _board_task(agent_session, other)

    resp = client.post("/agent/runs", json={"objective": "x", "task_id": str(foreign.id)})

    assert resp.status_code == 404, resp.text
    assert "slugify" not in resp.text
    assert enqueued == []
    assert agent_session.scalars(select(AgentRun)).all() == []


def test_run_list_is_newest_first_with_tracker_ref_and_times(
    client: TestClient, agent_session: Session
) -> None:
    """#222 criterion 1: the workspace's runs, newest first, with the issue they came from."""
    base = datetime(2026, 1, 1, tzinfo=UTC)
    older = AgentRun(
        workspace_id=TEST_WORKSPACE_ID,
        status=RunStatus.SUCCEEDED,
        inputs={"context": {"tracker": {"ref": "github_issues:acme/widgets#7"}}},
        created_at=base,
        completed_at=base + timedelta(minutes=5),
    )
    newer = AgentRun(
        workspace_id=TEST_WORKSPACE_ID,
        status=RunStatus.RUNNING,
        inputs={"objective": "free text"},
        created_at=base + timedelta(hours=1),
    )
    other = uuid.uuid4()
    agent_session.add(Workspace(id=other, name="Other", slug="other"))
    agent_session.add_all([older, newer])
    agent_session.commit()
    agent_session.add(AgentRun(workspace_id=other, status=RunStatus.RUNNING, inputs={}))
    agent_session.commit()

    resp = client.get("/agent/runs")

    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert [r["id"] for r in rows] == [str(newer.id), str(older.id)]
    assert rows[0]["status"] == "running"
    assert rows[0]["tracker_ref"] is None
    assert rows[0]["finished_at"] is None
    assert rows[1]["tracker_ref"] == "github_issues:acme/widgets#7"
    assert rows[1]["created_at"].startswith("2026-01-01T00:00")
    assert rows[1]["finished_at"].startswith("2026-01-01T00:05")

    page = client.get("/agent/runs", params={"limit": 1, "offset": 1}).json()
    assert [r["id"] for r in page] == [str(older.id)]


def test_a_repository_on_another_github_server_is_refused_at_run_start(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective]
) -> None:
    workspace_id = client.app.dependency_overrides[get_current_principal]().workspace_id
    agent_session.add(
        RepositoryConnection(
            workspace_id=workspace_id, repo_id="7", name="acme/api", host="git.example.test"
        )
    )
    agent_session.commit()
    body = {"objective": "x", "repo_targets": [{"repo": "acme/api"}]}

    resp = client.post("/agent/runs", json=body)

    assert resp.status_code == 422, resp.text
    for named in ("git.example.test", "server github.com", "SCF_GITHUB_API_URL"):
        assert named in resp.json()["detail"]
    assert enqueued == []
    assert agent_session.scalars(select(AgentRun)).all() == []

    # Also when it is registered on the deployment's server as well.
    agent_session.add(RepositoryConnection(workspace_id=workspace_id, repo_id="8", name="acme/api"))
    agent_session.commit()
    assert client.post("/agent/runs", json=body).status_code == 422
