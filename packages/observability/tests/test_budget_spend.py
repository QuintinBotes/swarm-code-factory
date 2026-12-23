"""A budget's calendar period, its projected spend and the runs that spent it (#626)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_db.base import Base
from scf_db.models import AgentRun, CostEvent, Project, RunStatus, Task, WorkflowRun, Workspace
from scf_db.models.enums import CostEventKind
from scf_obs.analytics.budgets import (
    RunSpend,
    SqlRunSpendReader,
    next_period,
    period_start,
    projected_spend,
)

WS = uuid.UUID("00000000-0000-0000-0000-000000000626")
WS2 = uuid.UUID("00000000-0000-0000-0000-000000000627")
SINCE = datetime(2026, 6, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("period", "at", "start", "following"),
    [
        ("daily", "2026-12-31T23:59", "2026-12-31", "2027-01-01"),
        ("weekly", "2026-12-10T08:00", "2026-12-07", "2026-12-14"),  # Monday to Monday
        ("weekly", "2026-12-07T00:00", "2026-12-07", "2026-12-14"),
        ("monthly", "2026-12-10T08:00", "2026-12-01", "2027-01-01"),
        ("monthly", "2026-01-31T08:00", "2026-01-01", "2026-02-01"),
        ("monthly", "2026-02-01T00:00", "2026-02-01", "2026-03-01"),
    ],
)
def test_a_period_is_a_utc_day_week_or_month(
    period: str, at: str, start: str, following: str
) -> None:
    now = datetime.fromisoformat(at).replace(tzinfo=UTC)
    assert period_start(period, now).isoformat() == f"{start}T00:00:00+00:00"
    assert next_period(period, now).isoformat() == f"{following}T00:00:00+00:00"


def _spent(usd: str, *, active: bool = False) -> RunSpend:
    return RunSpend(uuid.uuid4(), None, Decimal(usd), active)


def test_the_projection_adds_one_more_run_and_what_is_left_of_those_going() -> None:
    recent = [_spent("2"), _spent("4"), _spent("9", active=True), _spent("0")]
    runs = [_spent("1", active=True), _spent("5", active=True)]
    # A run costs 3: the first has 2 to go, the second is past it, and one more starts.
    assert projected_spend(Decimal("6"), runs, recent) == Decimal("11")
    assert projected_spend(Decimal("6"), runs, []) == Decimal("6")


@pytest.fixture(params=["sqlite", "postgres"])
def factory(request: pytest.FixtureRequest) -> Iterator[sessionmaker[Session]]:
    if request.param == "postgres":
        engine = request.getfixturevalue("pg_engine")
    else:
        engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sf() as session:
        session.add_all(
            [Workspace(id=WS, name="A", slug="a"), Workspace(id=WS2, name="B", slug="b")]
        )
        session.commit()
    yield sf
    Base.metadata.drop_all(engine)
    if request.param == "sqlite":
        engine.dispose()


def _task(session: Session) -> Task:
    project = Project(workspace_id=WS, name="P", key=f"P{uuid.uuid4().hex[:4]}")
    session.add(project)
    session.flush()
    task = Task(workspace_id=WS, project_id=project.id, key=f"{project.key}-1", title="T")
    session.add(task)
    session.flush()
    return task


def _run(
    session: Session,
    *costs: str,
    workspace_id: uuid.UUID = WS,
    repo: str = "org/api",
    automatic: bool | None = None,
    flow: WorkflowRun | None = None,
    task: Task | None = None,
    status: RunStatus = RunStatus.SUCCEEDED,
    at: datetime = SINCE + timedelta(days=1),
) -> uuid.UUID:
    context: dict[str, object] = {"repo_full_name": repo}
    if automatic is not None:
        context["automatic"] = automatic
    run = AgentRun(
        workspace_id=workspace_id,
        status=status,
        inputs={"context": context},
        workflow_run_id=flow.id if flow else None,
        task_id=task.id if task else None,
        created_at=at,
    )
    session.add(run)
    session.flush()
    for usd in costs:
        session.add(
            CostEvent(
                workspace_id=workspace_id,
                agent_run_id=run.id,
                kind=CostEventKind.COMPLETION,
                provider="anthropic",
                model="m",
                cost_usd=Decimal(usd),
                request_id=uuid.uuid4().hex,
                occurred_at=at,
            )
        )
    return run.id


def test_each_run_is_listed_once_with_what_it_spent_in_the_period(
    factory: sessionmaker[Session],
) -> None:
    with factory() as session:
        task = _task(session)
        flow = WorkflowRun(workspace_id=WS, task_id=task.id, status=RunStatus.RUNNING)
        session.add(flow)
        session.flush()
        direct = _run(session, "1", "2")
        # A workflow run's attempts are one run, going until the workflow run ends.
        _run(session, "4", flow=flow, task=task, status=RunStatus.FAILED)
        _run(session, "5", flow=flow, task=task)
        started = _run(session, status=RunStatus.RUNNING)
        _run(session, "8", at=SINCE - timedelta(days=1))  # in the period before
        _run(session, "9", workspace_id=WS2)
        session.commit()

    runs = SqlRunSpendReader(factory).runs(workspace_id=WS, since=SINCE)

    assert {run.run_id: run for run in runs} == {
        direct: RunSpend(direct, None, Decimal(3), False, unpriced_calls=2),
        flow.id: RunSpend(flow.id, task.id, Decimal(9), True, unpriced_calls=2),
        started: RunSpend(started, None, Decimal(0), True),
    }


def test_runs_are_filtered_by_project_repository_and_who_started_them(
    factory: sessionmaker[Session],
) -> None:
    with factory() as session:
        task = _task(session)
        flow = WorkflowRun(
            workspace_id=WS, task_id=task.id, context={"trigger": {"automatic": True}}
        )
        mine = WorkflowRun(
            workspace_id=WS, task_id=_task(session).id, context={"trigger": {"automatic": False}}
        )
        session.add_all([flow, mine])
        session.flush()
        _run(session, "1", flow=flow, task=task, repo="Org/Web")
        _run(session, "2", automatic=True)
        _run(session, "4", flow=mine)
        _run(session, "8", automatic=False)
        _run(session, "16")
        session.commit()

    def total(**filters: object) -> Decimal:
        runs = SqlRunSpendReader(factory).runs(workspace_id=WS, since=SINCE, **filters)  # type: ignore[arg-type]
        return sum((run.cost_usd for run in runs), Decimal(0))

    assert total() == 31
    assert total(automatic_only=True) == 3
    assert total(repository="org/web") == 1
    assert total(project_id=task.project_id) == 1
    assert total(repository="org/api", automatic_only=True) == 2
