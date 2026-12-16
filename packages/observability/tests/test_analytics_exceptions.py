"""Exceptions per 100 runs, by reason and repository (#625, criterion 4)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_db.base import Base
from scf_db.models import AgentRun, Project, RunStatus, SubAgentRun, Task, WorkflowRun, Workspace
from scf_obs.analytics.exceptions import RepositoryExceptions
from scf_obs.analytics.factory import SqlFactoryMetricsReader

WS = uuid.UUID("00000000-0000-0000-0000-0000000625c1")
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000625c2")
SINCE = datetime(2026, 6, 1, tzinfo=UTC)
UNTIL = datetime(2026, 7, 1, tzinfo=UTC)
T0 = datetime(2026, 6, 10, tzinfo=UTC)


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sf() as session:
        for ws in (WS, WS2):
            session.add(Workspace(id=ws, name=str(ws), slug=str(ws)))
            session.add(Project(id=ws, workspace_id=ws, name="P", key="P"))
        session.commit()
    yield sf
    engine.dispose()


def _workflow(
    factory: sessionmaker[Session],
    *targets: dict[str, Any],
    steps: list[tuple[str, dict[str, Any]]] | None = None,
    status: RunStatus = RunStatus.ESCALATED,
    trigger: dict[str, Any] | None = None,
    ws: uuid.UUID = WS,
    at: datetime = T0,
) -> None:
    with factory() as session:
        task = Task(
            workspace_id=ws,
            project_id=ws,
            key=uuid.uuid4().hex[:8],
            title="T",
            repo_targets=list(targets),
        )
        session.add(task)
        session.flush()
        run = WorkflowRun(
            workspace_id=ws,
            task_id=task.id,
            status=status,
            context={
                "trigger": trigger or {},
                "transitions": [
                    {"to_state": to, "event": "low_confidence", "payload": payload}
                    for to, payload in steps or []
                ],
            },
            created_at=at,
        )
        session.add(run)
        session.flush()
        # Its agent run is not another run.
        session.add(
            AgentRun(
                workspace_id=ws, workflow_run_id=run.id, status=RunStatus.ESCALATED, created_at=at
            )
        )
        session.commit()


def _agent(factory: sessionmaker[Session], repo: str | None, **values: Any) -> uuid.UUID:
    with factory() as session:
        run = AgentRun(
            workspace_id=WS,
            inputs={"context": {"repo_full_name": repo}} if repo else {},
            created_at=T0,
            **values,
        )
        session.add(run)
        session.commit()
        return run.id


def _report(factory: sessionmaker[Session], **filters: Any) -> list[RepositoryExceptions]:
    return (
        SqlFactoryMetricsReader(factory)
        .report(workspace_id=WS, since=SINCE, until=UNTIL, now=UNTIL, **filters)
        .exceptions
    )


def test_the_rate_is_reported_for_each_repository_and_reason(
    factory: sessionmaker[Session],
) -> None:
    api, web = {"repo": "org/api"}, {"repo": "org/web", "role": "primary"}
    person = "needs_human_input"
    _workflow(
        factory,
        api,
        steps=[
            (person, {"reason": "tests_weakened: tests/a.py"}),
            ("executing", {}),
            (person, {"reason": "agent failed", "stop": "budget"}),
        ],
    )
    _workflow(factory, api, steps=[("executing", {})], status=RunStatus.RUNNING)
    _workflow(factory, api, web, steps=[(person, {"reason": "reviewer_unavailable"})])
    _agent(factory, "org/api", status=RunStatus.FAILED, output={"stop_reason": "budget"})
    _agent(factory, "org/api", status=RunStatus.SUCCEEDED)
    _agent(factory, None, status=RunStatus.ESCALATED, output={"stop_reason": "unproven"})
    # None of these is a run of this workspace's window.
    _workflow(factory, api, steps=[(person, {})], ws=WS2)
    _workflow(factory, api, steps=[(person, {})], at=SINCE - timedelta(seconds=1))
    parent = _agent(factory, "org/web", status=RunStatus.SUCCEEDED)
    child = _agent(factory, "org/web", status=RunStatus.FAILED)
    with factory() as session:
        session.add(
            SubAgentRun(
                workspace_id=WS, parent_agent_run_id=parent, agent_run_id=child, role="implementer"
            )
        )
        session.commit()

    unnamed, org_api, org_web = _report(factory)

    assert (org_api.repository, org_api.runs, org_api.exceptions) == ("org/api", 4, 3)
    assert org_api.per_100_runs == 75
    assert org_api.by_reason == {"spend_cap": 50, "tests_weakened": 25}
    assert (org_web.repository, org_web.runs) == ("org/web", 2)
    assert org_web.by_reason == {"reviewer_unavailable": 50}
    assert (unnamed.repository, unnamed.by_reason) == (None, {"unproven": 100})


def test_the_report_s_filters_narrow_it(factory: sessionmaker[Session]) -> None:
    tracked = {"tracker": {"external_id": "1"}}
    _workflow(factory, {"repo": "org/api"}, trigger=tracked, steps=[("needs_human_input", {})])
    _workflow(factory, {"repo": "org/web"}, steps=[("executing", {})], status=RunStatus.RUNNING)

    assert [r.repository for r in _report(factory, repository="ORG/API")] == ["org/api"]
    assert [r.repository for r in _report(factory, source="tracker")] == ["org/api"]
    [web] = _report(factory, source="api")
    assert (web.repository, web.per_100_runs, web.by_reason) == ("org/web", 0, {})
