"""``GET /changes``: a window's landed and closed changes with their verdicts (#618)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scf_api.deps import Principal
from scf_api.main import create_app
from scf_api.routers.observability import get_factory_metrics_reader, get_outcome_store
from scf_contracts import UserRole
from scf_db.models import (
    AgentRun,
    ChangeOutcome,
    ChangeVerdict,
    RunStatus,
    SubAgentRun,
    Task,
    WorkflowRun,
)
from scf_db.models.deployment import Deployment, Environment, EnvironmentPipeline
from scf_db.models.enums import DeploymentState
from scf_db.models.planning import Incident
from scf_obs.analytics.factory import SqlFactoryMetricsReader
from scf_obs.outcome import SqlOutcomeStore

WS = uuid.UUID("00000000-0000-0000-0000-0000000618a1")
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000618a2")
NOW = datetime.now(UTC).replace(microsecond=0)
SINCE = NOW - timedelta(days=20)
REPO = "acme/app"


@pytest.fixture
def client(authenticate_app: Callable[..., FastAPI], workflow_db: Any) -> Iterator[TestClient]:
    app = workflow_db.install(create_app())
    authenticate_app(
        app,
        Principal(
            user_id=uuid.uuid4(),
            workspace_id=WS,
            role=UserRole.VIEWER,
            auth_method="test",
            scopes=["*"],
        ),
    )
    app.dependency_overrides[get_factory_metrics_reader] = lambda: SqlFactoryMetricsReader(
        workflow_db.factory
    )
    app.dependency_overrides[get_outcome_store] = lambda: SqlOutcomeStore(workflow_db.factory)
    with TestClient(app) as tc:
        yield tc


def _change(
    workflow_db: Any,
    number: int,
    outcome: str = "landed",
    *,
    at: datetime = NOW - timedelta(days=2),
    run_status: RunStatus = RunStatus.SUCCEEDED,
    workspace_id: uuid.UUID = WS,
    **values: Any,
) -> tuple[uuid.UUID, uuid.UUID]:
    """An attempt whose pull request ended: (agent run id, change id)."""
    workflow_db.seed_task(workspace_id)
    with workflow_db.factory() as s:
        run = AgentRun(
            workspace_id=workspace_id,
            status=run_status,
            created_at=at - timedelta(hours=1),
            completed_at=at,
        )
        s.add(run)
        s.flush()
        change = ChangeOutcome(
            workspace_id=workspace_id,
            agent_run_id=run.id,
            repo_full_name=values.pop("repo", REPO),
            pr_number=number,
            outcome=outcome,
            outcome_at=at,
            **values,
        )
        s.add(change)
        s.commit()
        return run.id, change.id


def _get(client: TestClient, **params: Any) -> dict[str, Any]:
    resp = client.get("/changes", params={"since": SINCE.isoformat(), **params})
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


def _numbers(body: dict[str, Any]) -> list[int]:
    return [item["pr_number"] for item in body["items"]]


def test_lists_this_workspaces_changes_newest_first(client: TestClient, workflow_db: Any) -> None:
    run_id, change_id = _change(workflow_db, 1, at=NOW - timedelta(days=3))
    _change(workflow_db, 2, "closed", at=NOW - timedelta(days=1))
    _change(workflow_db, 99, workspace_id=WS2)

    body = _get(client)

    assert _numbers(body) == [2, 1]
    closed, landed = body["items"]
    assert (closed["outcome"], closed["verdict"], closed["incidents"]) == ("closed", None, [])
    assert landed["outcome"] == "landed"
    assert (landed["id"], landed["agent_run_id"]) == (str(change_id), str(run_id))
    assert (landed["repository"], landed["reverted"]) == (REPO, False)


def test_filters_by_repository_and_window(client: TestClient, workflow_db: Any) -> None:
    _change(workflow_db, 1)
    _change(workflow_db, 2, repo="acme/other")
    _change(workflow_db, 3, at=SINCE - timedelta(days=1))

    assert _numbers(_get(client, repository="ACME/App")) == [1]
    assert _numbers(_get(client, until=(NOW - timedelta(days=3)).isoformat())) == []
    late = {"since": NOW.isoformat(), "until": SINCE.isoformat()}
    assert client.get("/changes", params=late).status_code == 422
    # Without a window: the last 30 days, as the factory metrics default.
    assert sorted(i["pr_number"] for i in client.get("/changes").json()["items"]) == [1, 2, 3]


def test_counts_agree_with_the_factory_metrics_of_the_same_window(
    client: TestClient, workflow_db: Any
) -> None:
    landed = NOW - timedelta(days=5)
    _change(workflow_db, 1)
    _change(workflow_db, 2, at=landed, reverted_at=landed + timedelta(days=1))
    _change(workflow_db, 3, "closed")
    # Reverted after the revert rate's 30 days: counted by neither.
    old = SINCE - timedelta(days=40)
    late, _ = _change(workflow_db, 4, at=old, reverted_at=old + timedelta(days=31))
    # It settles in the window: its run ended long after its pull request landed.
    with workflow_db.factory() as s:
        s.get(AgentRun, late).completed_at = NOW - timedelta(days=1)
        s.commit()
    # None of these is a settled attempt of the window.
    _change(workflow_db, 5, run_status=RunStatus.RUNNING)
    _change(workflow_db, 6, at=SINCE - timedelta(days=1))
    child, _ = _change(workflow_db, 7)
    with workflow_db.factory() as s:
        parent = s.get(AgentRun, late)
        s.add(
            SubAgentRun(
                workspace_id=WS, parent_agent_run_id=parent.id, agent_run_id=child, role="coder"
            )
        )
        s.commit()

    for repository in ({}, {"repository": REPO}, {"repository": "acme/none"}):
        window = {"since": SINCE.isoformat(), "until": NOW.isoformat(), **repository}
        body = client.get("/changes", params=window).json()
        factory = client.get("/observability/analytics/factory", params=window).json()

        assert body["landed"] == factory["cost_per_merged_change"]["denominator"]
        assert body["reverted"] == factory["revert_rate"]["numerator"]
        assert body["landed"] + body["closed"] == factory["autonomous_merge_rate"]["denominator"]
        assert len(body["items"]) == body["landed"] + body["closed"]
        assert sum(i["reverted"] for i in body["items"]) == body["reverted"]

    body = _get(client)
    assert (body["landed"], body["closed"], body["reverted"]) == (3, 1, 1)
    assert sorted(_numbers(body)) == [1, 2, 3, 4]


def test_counts_cover_the_window_not_the_page(client: TestClient, workflow_db: Any) -> None:
    for number in range(1, 4):
        _change(workflow_db, number, at=NOW - timedelta(days=number))

    body = _get(client, limit=2)
    assert (_numbers(body), body["landed"]) == ([1, 2], 3)
    assert _numbers(_get(client, limit=2, offset=2)) == [3]
    assert client.get("/changes", params={"limit": 0}).status_code == 422


def _deploy(workflow_db: Any, run_id: uuid.UUID, *, at: datetime, health: str | None) -> uuid.UUID:
    """The run's change shipped to a target environment with a health check."""
    with workflow_db.factory() as s:
        project_id = s.query(Task).filter(Task.workspace_id == WS).first().project_id
        pipeline = EnvironmentPipeline(workspace_id=WS, project_id=project_id, repo_id=REPO)
        s.add(pipeline)
        s.flush()
        env = Environment(
            workspace_id=WS,
            pipeline_id=pipeline.id,
            name="production",
            rank=0,
            health_check={"kind": "http"},
        )
        s.add(env)
        s.flush()
        deployment = Deployment(
            workspace_id=WS,
            project_id=project_id,
            pipeline_id=pipeline.id,
            environment_id=env.id,
            environment_name="production",
            repo_id=REPO,
            commit_sha="a" * 40,
            agent_run_id=run_id,
            initiated_by="user:x",
            state=DeploymentState.SUCCEEDED,
            health_status=health,
            finished_at=at,
        )
        s.add(deployment)
        s.commit()
        return deployment.id


def test_links_the_incidents_of_the_deployment_that_shipped_the_change(
    client: TestClient, workflow_db: Any
) -> None:
    run_id, _ = _change(workflow_db, 1)
    _change(workflow_db, 2)
    deployment = _deploy(workflow_db, run_id, at=NOW - timedelta(days=1), health="passing")
    with workflow_db.factory() as s:
        project_id = s.get(Deployment, deployment).project_id
        incident = Incident(
            workspace_id=WS,
            project_id=project_id,
            key="INC-1",
            title="Errors up",
            deployment_id=deployment,
            detected_at=NOW - timedelta(hours=2),
        )
        s.add_all(
            [
                incident,
                Incident(workspace_id=WS, project_id=project_id, key="INC-2", title="Unrelated"),
            ]
        )
        s.commit()
        incident_id = incident.id

    items = {i["pr_number"]: i for i in _get(client)["items"]}

    assert [i["id"] for i in items[1]["incidents"]] == [str(incident_id)]
    assert items[1]["incidents"][0]["title"] == "Errors up"
    assert items[1]["verdict"] == "failed"
    # Never deployed: nothing to measure, which is not "worked".
    assert (items[2]["incidents"], items[2]["verdict"]) == ([], "unmeasured")


@pytest.mark.parametrize(
    ("days", "health", "verdict"),
    [(1, "passing", "pending"), (9, "passing", "worked"), (9, "failing", "unmeasured")],
)
def test_a_change_the_sweep_has_not_reached_gets_the_verdict_it_would_decide(
    client: TestClient, workflow_db: Any, days: int, health: str, verdict: str
) -> None:
    run_id, _ = _change(workflow_db, 1, at=NOW - timedelta(days=10))
    _deploy(workflow_db, run_id, at=NOW - timedelta(days=days), health=health)

    assert _get(client)["items"][0]["verdict"] == verdict


def test_a_recorded_verdict_is_the_one_shown(client: TestClient, workflow_db: Any) -> None:
    _, change_id = _change(workflow_db, 1)
    with workflow_db.factory() as s:
        s.add(
            ChangeVerdict(
                workspace_id=WS, change_outcome_id=change_id, verdict="worked", decided_at=NOW
            )
        )
        s.commit()

    assert _get(client)["items"][0]["verdict"] == "worked"


def test_a_governed_change_names_its_run_and_task(client: TestClient, workflow_db: Any) -> None:
    run_id, _ = _change(workflow_db, 1)
    task_id = workflow_db.seed_task(WS)
    with workflow_db.factory() as s:
        flow = WorkflowRun(
            workspace_id=WS,
            task_id=task_id,
            status=RunStatus.SUCCEEDED,
            completed_at=NOW - timedelta(days=1),
        )
        s.add(flow)
        s.flush()
        run = s.get(AgentRun, run_id)
        run.workflow_run_id, run.task_id = flow.id, task_id
        s.commit()
        flow_id = flow.id

    item = _get(client)["items"][0]
    assert (item["workflow_run_id"], item["task_id"]) == (str(flow_id), str(task_id))
