"""Spec M M3: ``POST /agent/runs`` with a ``tracker_ref`` (and acceptance 5/6).

A ``tracker_ref`` resolves through the PM link store / connection to the same
objective builder the webhook dispatch uses; unknown or foreign refs are 404;
caller-forged tracker context is stripped; a workspace with no tracker keeps
today's native run behaviour unchanged.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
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
from scf_api.routers.agent import (
    get_agent_enqueue,
    get_agent_runner,
    get_tracker_adapter_factory,
)
from scf_contracts import AgentObjective
from scf_contracts.enums import Direction
from scf_contracts.pm import ExternalTask, RoutingFacts, StatusCategory
from scf_contracts.pm import PMProvider as ContractsProvider
from scf_db.models import Project, RepositoryConnection, Task, Workspace
from scf_db.models.enums import PMConnectionStatus
from scf_db.models.enums import PMProvider as DbPMProvider
from scf_db.models.pm import PMConnection, PMTaskLink
from scf_db.models.routing import BoardRoute, BoardRouteTarget
from scf_db.models.runs import WorkflowRun
from scf_integrations.pm.errors import ExternalNotFound, ProviderError

TEST_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
OTHER_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c9")


class FakeTrackerAdapter:
    provider = ContractsProvider.github_issues

    def __init__(self) -> None:
        self.fetch_calls: list[str] = []
        self.labels = ["scf:run"]

    def map_status(self, value: str, direction: Direction) -> str:
        return StatusCategory.started.value

    def map_priority(self, value: str, direction: Direction) -> str:
        return value

    def map_fields(self, fields: dict, direction: Direction) -> dict:
        return dict(fields)

    async def fetch_external(self, external_id: str) -> ExternalTask:
        self.fetch_calls.append(external_id)
        if external_id == "999":
            raise ExternalNotFound("no such issue")
        return ExternalTask(
            provider=ContractsProvider.github_issues,
            external_id=external_id,
            external_key=f"acme/widgets#{external_id}",
            url=f"https://github.com/acme/widgets/issues/{external_id}",
            title="Tracker title",
            description_md="Do it.\n\n## Acceptance criteria\n- It works\n",
            status_name="open",
            status_category=StatusCategory.unstarted,
            labels=self.labels,
            external_updated_at=datetime(2026, 11, 7, tzinfo=UTC),
            routing=RoutingFacts(labels=self.labels, repository="acme/widgets"),
        )


@pytest.fixture
def enqueued() -> list[AgentObjective]:
    return []


@pytest.fixture
def tracker_adapter() -> FakeTrackerAdapter:
    return FakeTrackerAdapter()


@pytest.fixture
def client(
    authenticate_app: Callable[..., FastAPI],
    agent_session: Session,
    enqueued: list[AgentObjective],
    tracker_adapter: FakeTrackerAdapter,
) -> Iterator[TestClient]:
    app = create_app()
    authenticate_app(app)
    model = ScriptedModelClient(responses=[], default=finish_response("done"))
    app.dependency_overrides[get_agent_runner] = lambda: AgentRunner(model)
    app.dependency_overrides[get_db] = lambda: agent_session
    app.dependency_overrides[get_agent_enqueue] = lambda: enqueued.append
    app.dependency_overrides[get_tracker_adapter_factory] = lambda: (
        lambda connection: tracker_adapter
    )
    with TestClient(app) as c:
        yield c


def _seed_tracker(
    session: Session,
    *,
    workspace_id: uuid.UUID = TEST_WORKSPACE_ID,
    with_link: bool = False,
    external_project_key: str = "acme/widgets",
    routes: list[tuple[int, dict, list[str]]] | None = None,
    task_repo: str | None = None,
) -> tuple[uuid.UUID, uuid.UUID | None]:
    """Seed project + repo connections + github_issues PM connection (+ link).

    The board's routes (#374) default to one route sending everything to
    acme/widgets; ``routes`` are ``(priority, match, [repository paths])``.
    """
    if session.get(Workspace, workspace_id) is None:
        session.add(Workspace(id=workspace_id, name="Ws", slug=f"ws-{str(workspace_id)[-4:]}"))
        session.flush()
    project = Project(workspace_id=workspace_id, name="Core", key=f"K{str(workspace_id)[-2:]}")
    session.add(project)
    session.flush()
    repos = {
        path: RepositoryConnection(workspace_id=workspace_id, repo_id=path, name=path)
        for path in ("acme/widgets", "acme/web", "acme/docs")
    }
    session.add_all(repos.values())
    conn = PMConnection(
        workspace_id=workspace_id,
        provider=DbPMProvider.GITHUB_ISSUES,
        name="GitHub Issues",
        project_id=project.id,
        external_project_key=external_project_key,
        external_project_id="10",
        config={"dispatch": {}},
        status=PMConnectionStatus.CONNECTED,
    )
    session.add(conn)
    session.flush()
    _add_routes(session, workspace_id, repos, routes, pm_connection_id=conn.id)
    task_id = None
    if with_link:
        task = Task(
            workspace_id=workspace_id,
            project_id=project.id,
            key="CORE-42",
            title="T",
            repo_targets=[{"repo": task_repo}] if task_repo else [],
        )
        session.add(task)
        session.flush()
        task_id = task.id
        session.add(
            PMTaskLink(
                workspace_id=workspace_id,
                connection_id=conn.id,
                scf_task_id=task.id,
                provider=DbPMProvider.GITHUB_ISSUES,
                external_id="42",
                external_key="acme/widgets#42",
                external_url="https://github.com/acme/widgets/issues/42",
            )
        )
    session.commit()
    return conn.id, task_id


def _add_routes(
    session: Session,
    workspace_id: uuid.UUID,
    repos: dict[str, RepositoryConnection],
    routes: list[tuple[int, dict, list[str]]] | None,
    **board: uuid.UUID,
) -> None:
    session.flush()
    for priority, match, paths in [(1000, {}, ["acme/widgets"])] if routes is None else routes:
        session.add(
            BoardRoute(
                workspace_id=workspace_id,
                priority=priority,
                match=match,
                targets=[
                    BoardRouteTarget(
                        repository_connection_id=repos[path].id,
                        role="primary" if i == 0 else "secondary",
                        position=i,
                    )
                    for i, path in enumerate(paths)
                ],
                **board,
            )
        )


def test_tracker_ref_builds_objective_from_refetched_issue(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    tracker_adapter: FakeTrackerAdapter,
) -> None:
    connection_id, _ = _seed_tracker(agent_session)
    resp = client.post("/agent/runs", json={"tracker_ref": "github_issues:acme/widgets#42"})
    assert resp.status_code == 202, resp.text
    assert tracker_adapter.fetch_calls == ["42"]
    (objective,) = enqueued
    assert objective.objective == "Tracker title"
    assert [c.text for c in objective.acceptance_criteria] == ["It works"]
    assert objective.context["source"] == "github_issues:acme/widgets#42"
    assert objective.context["tracker"]["connection_id"] == str(connection_id)
    assert objective.context["actor"].startswith("user:")
    assert objective.context["repo_full_name"] == "acme/widgets"
    assert objective.context["workspace_id"] == str(TEST_WORKSPACE_ID)


def test_tracker_ref_resolves_url_form_project_key(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    tracker_adapter: FakeTrackerAdapter,
) -> None:
    """A connection stored with a URL-form key still resolves owner/repo refs."""
    _seed_tracker(agent_session, external_project_key="https://github.com/acme/widgets")
    resp = client.post("/agent/runs", json={"tracker_ref": "github_issues:acme/widgets#42"})
    assert resp.status_code == 202, resp.text
    assert tracker_adapter.fetch_calls == ["42"]


def test_tracker_ref_resolves_through_link_store_to_task(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
) -> None:
    _, task_id = _seed_tracker(agent_session, with_link=True)
    resp = client.post("/agent/runs", json={"tracker_ref": "github_issues:acme/widgets#42"})
    assert resp.status_code == 202, resp.text
    assert resp.json()["task_id"] == str(task_id)
    assert enqueued[0].task_id == task_id


def test_a_tracker_that_cannot_be_reached_says_why(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refused(_self: FakeTrackerAdapter, _external_id: str) -> ExternalTask:
        raise ProviderError("ghe.internal is not a public address")

    monkeypatch.setattr(FakeTrackerAdapter, "fetch_external", refused)
    _seed_tracker(agent_session)
    resp = client.post("/agent/runs", json={"tracker_ref": "github_issues:acme/widgets#42"})
    assert (resp.status_code, resp.json()["detail"]) == (
        502,
        "ghe.internal is not a public address",
    )
    assert enqueued == []


@pytest.mark.parametrize(
    "ref",
    ["github_issues:acme/widgets#999", "github_issues:other/repo#1", "nonsense", "jira:ENG-1"],
)
def test_unknown_tracker_ref_is_404(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective], ref: str
) -> None:
    _seed_tracker(agent_session)
    resp = client.post("/agent/runs", json={"tracker_ref": ref})
    assert resp.status_code == 404
    assert enqueued == []


def test_foreign_tracker_ref_is_404(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective]
) -> None:
    _seed_tracker(agent_session, workspace_id=OTHER_WORKSPACE_ID, with_link=True)
    resp = client.post("/agent/runs", json={"tracker_ref": "github_issues:acme/widgets#42"})
    assert resp.status_code == 404
    assert enqueued == []


def test_caller_forged_tracker_context_is_stripped(
    client: TestClient, enqueued: list[AgentObjective]
) -> None:
    resp = client.post(
        "/agent/runs",
        json={
            "objective": "plain",
            "context": {
                "tracker": {"connection_id": "evil", "external_id": "1"},
                "source": "github_issues:evil/repo#1",
                "actor": "pm:evil",
                "note": "kept",
            },
        },
    )
    assert resp.status_code == 202, resp.text
    (objective,) = enqueued
    assert "tracker" not in objective.context
    assert "source" not in objective.context
    assert "actor" not in objective.context
    assert objective.context["note"] == "kept"


def test_no_tracker_workspace_keeps_native_behaviour(
    client: TestClient, enqueued: list[AgentObjective]
) -> None:
    """Acceptance 5: with no tracker connected, runs behave exactly as before."""
    resp = client.post("/agent/runs", json={"objective": "Investigate the bug"})
    assert resp.status_code == 202, resp.text
    (objective,) = enqueued
    assert objective.objective == "Investigate the bug"
    assert "tracker" not in objective.context
    assert "source" not in objective.context


def test_objective_required_without_tracker_ref(client: TestClient) -> None:
    resp = client.post("/agent/runs", json={})
    assert resp.status_code == 422


def test_a_linked_tracker_ref_under_temporal_starts_a_governed_run(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    fake_temporal: Any,
) -> None:
    """#276: a tracker run that changes a repository is governed too. The issue's
    text is the kept objective, labelled with its source, with its tracker block."""
    connection_id, task_id = _seed_tracker(agent_session, with_link=True)

    resp = client.post("/agent/runs", json={"tracker_ref": "github_issues:acme/widgets#42"})

    assert resp.status_code == 202, resp.text
    assert enqueued == []
    [run] = agent_session.scalars(select(WorkflowRun)).all()
    assert resp.json()["workflow_run_id"] == str(run.id)
    trigger = run.context["trigger"]
    assert trigger["source_label"] == "github_issues:acme/widgets#42"
    assert trigger["tracker"]["connection_id"] == str(connection_id)
    assert trigger["objective"]["objective"] == "Tracker title"
    assert trigger["objective"]["task_id"] == str(task_id)


def test_an_unlinked_tracker_ref_under_temporal_needs_a_task(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    fake_temporal: Any,
) -> None:
    _seed_tracker(agent_session)

    resp = client.post("/agent/runs", json={"tracker_ref": "github_issues:acme/widgets#42"})

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"].startswith("governed_run_requires_task: ")
    assert enqueued == [] and fake_temporal.started == []


# --------------------------------------------------------------------------- #
# Board routes choose the repository (#374)                                    #
# --------------------------------------------------------------------------- #

REF = {"tracker_ref": "github_issues:acme/widgets#42"}


def test_tracker_ref_runs_on_the_repository_the_boards_routes_choose(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    tracker_adapter: FakeTrackerAdapter,
) -> None:
    _seed_tracker(
        agent_session,
        routes=[(1, {"labels": ["docs"]}, ["acme/docs"]), (1000, {}, ["acme/widgets"])],
    )
    tracker_adapter.labels = ["scf:run", "Docs"]
    assert client.post("/agent/runs", json=REF).status_code == 202
    assert enqueued[0].context["repo_full_name"] == "acme/docs"


def test_the_issues_own_repository_is_a_fact_routes_match_on(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective]
) -> None:
    _seed_tracker(agent_session, routes=[(1, {"repository": "acme/widgets"}, ["acme/web"])])
    assert client.post("/agent/runs", json=REF).status_code == 202
    assert enqueued[0].context["repo_full_name"] == "acme/web"


@pytest.mark.parametrize(
    ("routes", "detail"),
    [
        ([], "unroutable: the board has no routes"),
        ([(1, {"labels": ["docs"]}, ["acme/docs"])], "unroutable: no route of the board matches"),
        ([(1, {}, ["acme/docs"]), (1, {}, ["acme/web"])], "ambiguous: 2 routes of priority 1"),
    ],
    ids=["no-routes", "no-match", "ambiguous"],
)
def test_an_item_the_routes_do_not_place_is_422_with_the_reason(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    routes: list[tuple[int, dict, list[str]]],
    detail: str,
) -> None:
    _seed_tracker(agent_session, routes=routes)
    resp = client.post("/agent/runs", json=REF)
    assert resp.status_code == 422
    assert resp.json()["detail"].startswith(detail)
    assert enqueued == []


def test_a_route_with_two_repositories_starts_one_governed_run_on_both(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective], fake_temporal: Any
) -> None:
    """#381: the task then names both, the route's first one as its primary."""
    _, task_id = _seed_tracker(
        agent_session, with_link=True, routes=[(1, {}, ["acme/widgets", "acme/web"])]
    )
    resp = client.post("/agent/runs", json=REF)
    assert resp.status_code == 202, resp.text
    [run] = agent_session.scalars(select(WorkflowRun)).all()
    assert run.task_id == task_id and len(fake_temporal.started) == 1 and enqueued == []
    agent_session.expire_all()
    task = agent_session.get(Task, task_id)
    assert task is not None
    assert [(t["repo"], t["role"]) for t in task.repo_targets] == [
        ("acme/widgets", "primary"),
        ("acme/web", "secondary"),
    ]


def test_a_route_with_two_repositories_is_refused_without_the_durable_engine(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective]
) -> None:
    _seed_tracker(agent_session, with_link=True, routes=[(1, {}, ["acme/widgets", "acme/web"])])
    resp = client.post("/agent/runs", json=REF)
    assert resp.status_code == 409
    assert resp.json()["detail"].startswith("multi_repository_route: ")
    assert enqueued == []


@pytest.mark.parametrize(
    ("targets", "why"),
    [
        ([("acme/widgets", "primary", []), ("acme/widgets", "secondary", [])], "more than once"),
        ([("acme/widgets", "primary", []), ("acme/web", "primary", [])], "exactly one primary"),
        (
            [
                ("acme/widgets", "primary", ["acme/web"]),
                ("acme/web", "secondary", ["acme/widgets"]),
            ],
            "cyclic repo dependency",
        ),
        (
            [("acme/widgets", "primary", []), ("acme/web", "secondary", [], "branch")],
            "delivery 'branch' is for a task with one repository",
        ),
    ],
    ids=["duplicate", "two-primaries", "cycle", "branch-delivery"],
)
def test_repositories_no_run_can_order_are_refused_before_anything_starts(
    client: TestClient,
    agent_session: Session,
    fake_temporal: Any,
    targets: list[tuple[Any, ...]],
    why: str,
) -> None:
    _, task_id = _seed_tracker(agent_session, with_link=True)
    task = agent_session.get(Task, task_id)
    assert task is not None
    task.repo_targets = [
        {"repo": r, "role": role, "depends_on": deps, **({"delivery": d[0]} if d else {})}
        for r, role, deps, *d in targets
    ]
    agent_session.commit()
    resp = client.post(
        "/agent/runs",
        json={"objective": "x", "task_id": str(task_id), "repo_targets": task.repo_targets},
    )
    assert resp.status_code == 409, resp.text
    assert "repo_targets: " in resp.json()["detail"] and why in resp.json()["detail"]
    assert fake_temporal.started == []
    assert agent_session.scalars(select(WorkflowRun)).all() == []


def test_a_caller_target_must_be_one_of_the_boards_route_targets(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective]
) -> None:
    _seed_tracker(
        agent_session,
        routes=[(1, {"labels": ["docs"]}, ["acme/docs"]), (1000, {}, ["acme/widgets"])],
    )
    resp = client.post("/agent/runs", json={**REF, "repo_targets": [{"repo": "acme/docs"}]})
    assert resp.status_code == 202, resp.text
    assert enqueued[0].context["repo_full_name"] == "acme/docs"

    resp = client.post("/agent/runs", json={**REF, "repo_targets": [{"repo": "acme/web"}]})
    assert resp.status_code == 422
    assert "not a target of this board's routes" in resp.json()["detail"]
    assert len(enqueued) == 1


def test_a_linked_task_on_another_repository_is_refused_as_before(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective], fake_temporal: Any
) -> None:
    _seed_tracker(agent_session, with_link=True, task_repo="acme/other")
    resp = client.post("/agent/runs", json=REF)
    assert resp.status_code == 409
    assert resp.json()["detail"] == "task_repository_mismatch"
    assert fake_temporal.started == []


def _native_task(
    session: Session,
    routes: list[tuple[int, dict, list[str]]] | None,
    *,
    repo_targets: list[dict] | None = None,
    labels: list[str] | None = None,
) -> uuid.UUID:
    project = Project(workspace_id=TEST_WORKSPACE_ID, name="Native", key="NAT")
    session.add(project)
    session.flush()
    repos = {
        path: RepositoryConnection(workspace_id=TEST_WORKSPACE_ID, repo_id=path, name=path)
        for path in ("acme/widgets", "acme/web", "acme/docs")
    }
    session.add_all(repos.values())
    _add_routes(session, TEST_WORKSPACE_ID, repos, routes or [], project_id=project.id)
    task = Task(
        workspace_id=TEST_WORKSPACE_ID,
        project_id=project.id,
        key="NAT-1",
        title="Native",
        repo_targets=repo_targets or [],
        labels=labels or [],
    )
    session.add(task)
    session.commit()
    return task.id


def test_a_native_task_without_a_repository_takes_its_projects_route(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective]
) -> None:
    task_id = _native_task(
        agent_session,
        [(1, {"labels": ["web"]}, ["acme/web"]), (1000, {}, ["acme/widgets"])],
        labels=["web"],
    )
    resp = client.post("/agent/runs", json={"objective": "x", "task_id": str(task_id)})
    assert resp.status_code == 202, resp.text
    assert [t.repo for t in enqueued[0].repo_targets] == ["acme/web"]


def test_a_native_task_naming_a_repository_keeps_it(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective]
) -> None:
    task_id = _native_task(
        agent_session, [(1000, {}, ["acme/widgets"])], repo_targets=[{"repo": "acme/docs"}]
    )
    resp = client.post("/agent/runs", json={"objective": "x", "task_id": str(task_id)})
    assert resp.status_code == 202, resp.text
    assert enqueued[0].repo_targets == []  # not the route's acme/widgets


def test_a_native_run_routed_away_from_its_tasks_repository_is_refused(
    client: TestClient, agent_session: Session, fake_temporal: Any
) -> None:
    task_id = _native_task(agent_session, [(1000, {}, ["acme/widgets"])])
    body = {"objective": "x", "task_id": str(task_id)}
    assert client.post("/agent/runs", json=body).status_code == 202  # claims acme/widgets
    assert agent_session.get(Task, task_id).repo_targets[0]["repo"] == "acme/widgets"
    resp = client.post("/agent/runs", json={**body, "repo_targets": [{"repo": "acme/web"}]})
    assert resp.status_code == 409
    assert resp.json()["detail"] == "task_repository_mismatch"


@pytest.mark.parametrize(
    ("routes", "code", "detail"),
    [
        ([(1, {"labels": ["web"]}, ["acme/web"])], 422, "unroutable: "),
        ([(1, {}, ["acme/web", "acme/docs"])], 409, "multi_repository_route: "),
    ],
)
def test_a_native_task_its_routes_do_not_place_is_refused(
    client: TestClient,
    agent_session: Session,
    enqueued: list[AgentObjective],
    routes: list[tuple[int, dict, list[str]]],
    code: int,
    detail: str,
) -> None:
    task_id = _native_task(agent_session, routes)
    resp = client.post("/agent/runs", json={"objective": "x", "task_id": str(task_id)})
    assert resp.status_code == code
    assert resp.json()["detail"].startswith(detail)
    assert enqueued == []


def test_a_native_task_in_a_project_without_routes_runs_as_before(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective]
) -> None:
    task_id = _native_task(agent_session, None)
    resp = client.post("/agent/runs", json={"objective": "x", "task_id": str(task_id)})
    assert resp.status_code == 202, resp.text
    assert enqueued[0].repo_targets == []
