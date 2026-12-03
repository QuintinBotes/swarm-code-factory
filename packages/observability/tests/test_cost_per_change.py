"""Itemised cost per delivered change (#229), on SQLite and on Postgres when configured."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    ApprovalGate,
    ApprovalRequest,
    ApprovalStatus,
    ChangeOutcome,
    CostEvent,
    CostEventKind,
    ModelPrice,
    Project,
    RunStatus,
    Task,
    WorkflowRun,
    Workspace,
)
from scf_obs.analytics.factory import SqlFactoryMetricsReader
from scf_obs.cost.per_change import SqlChangeCostReader

WS = uuid.UUID("00000000-0000-0000-0000-0000000229a1")
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000229a2")
SINCE = datetime(2026, 6, 1, tzinfo=UTC)
UNTIL = datetime(2026, 7, 1, tzinfo=UTC)
T0 = datetime(2026, 6, 10, tzinfo=UTC)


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
            [Workspace(id=WS, name="A", slug="a229"), Workspace(id=WS2, name="B", slug="b229")]
        )
        session.commit()
    yield sf
    if request.param == "postgres":
        Base.metadata.drop_all(engine)
    else:
        engine.dispose()


class Seed:
    """Builds runs, outcomes and ledger entries in one session."""

    def __init__(self, session: Session, workspace_id: uuid.UUID = WS) -> None:
        self.session = session
        self.ws = workspace_id
        self.price = ModelPrice(provider="anthropic", model="m", effective_from=T0)
        session.add(self.price)
        project = Project(workspace_id=workspace_id, name="P", key=f"P{uuid.uuid4().hex[:4]}")
        session.add(project)
        session.flush()
        self.project_id = project.id

    def task(self) -> Task:
        task = Task(
            workspace_id=self.ws,
            project_id=self.project_id,
            key=f"T-{uuid.uuid4().hex[:6]}",
            title="t",
        )
        self.session.add(task)
        self.session.flush()
        return task

    def run(
        self,
        *,
        at: datetime = T0,
        task: Task | None = None,
        landed_after: timedelta | None = None,
        status: RunStatus = RunStatus.SUCCEEDED,
        **extra: Any,
    ) -> AgentRun:
        run = AgentRun(
            workspace_id=self.ws,
            status=status,
            inputs={"task_id": str(task.id)} if task else {},
            created_at=at,
            completed_at=at + timedelta(hours=1),
            **extra,
        )
        self.session.add(run)
        self.session.flush()
        if landed_after is not None:
            self.session.add(
                ChangeOutcome(
                    workspace_id=self.ws,
                    agent_run_id=run.id,
                    repo_full_name="org/api",
                    pr_number=run.id.int % 10_000,
                    outcome="landed",
                    outcome_at=at + landed_after,
                )
            )
            self.session.flush()
        return run

    def cost(self, run: AgentRun, usd: str, *, priced: bool = True, tokens: int = 0) -> None:
        self.session.add(
            CostEvent(
                workspace_id=self.ws,
                agent_run_id=run.id,
                kind=CostEventKind.COMPLETION,
                provider="anthropic",
                model="m",
                prompt_tokens=tokens,
                cost_usd=Decimal(usd),
                price_id=self.price.id if priced else None,
                request_id=uuid.uuid4().hex,
                occurred_at=run.created_at,
            )
        )

    def change_id(self, run: AgentRun) -> uuid.UUID:
        outcome = self.session.query(ChangeOutcome).filter_by(agent_run_id=run.id).one()
        return outcome.id


def test_model_usage_is_the_ledger_sum_of_every_run_that_produced_the_change(factory) -> None:
    with factory() as session:
        seed = Seed(session)
        workflow = WorkflowRun(
            workspace_id=WS, task_id=seed.task().id, status=RunStatus.SUCCEEDED, completed_at=T0
        )
        session.add(workflow)
        session.flush()
        first = seed.run(workflow_run_id=workflow.id)
        second = seed.run(
            at=T0 + timedelta(minutes=5),
            workflow_run_id=workflow.id,
            landed_after=timedelta(hours=2),
        )
        seed.cost(first, "1.23456789")
        seed.cost(second, "0.00000001")
        seed.cost(second, "2.5")
        change_id = seed.change_id(second)
        session.commit()

    change = SqlChangeCostReader(factory).change(workspace_id=WS, change_id=change_id)

    assert change is not None
    assert change.model_usage.cost_usd == Decimal("3.73456790")
    assert change.total_usd == Decimal("3.73456790")


def test_rework_is_later_runs_on_the_same_task_and_is_not_model_usage(factory) -> None:
    with factory() as session:
        seed = Seed(session)
        task = seed.task()
        landed = seed.run(task=task, landed_after=timedelta(hours=2))
        fix = seed.run(at=T0 + timedelta(days=1), task=task)
        other = seed.run(at=T0 + timedelta(days=1), task=seed.task())
        seed.cost(landed, "4")
        seed.cost(fix, "1.5")
        seed.cost(other, "7")
        change_id = seed.change_id(landed)
        session.commit()

    change = SqlChangeCostReader(factory).change(workspace_id=WS, change_id=change_id)

    assert change is not None
    assert change.model_usage.cost_usd == Decimal("4")
    assert change.rework.cost_usd == Decimal("1.5")
    assert change.total_usd == Decimal("5.5")


def test_a_later_change_of_its_own_is_never_rework_of_an_earlier_one(factory) -> None:
    with factory() as session:
        seed = Seed(session)
        task = seed.task()
        first = seed.run(task=task, landed_after=timedelta(hours=2))
        second = seed.run(at=T0 + timedelta(days=1), task=task, landed_after=timedelta(hours=2))
        seed.cost(first, "1")
        seed.cost(second, "2")
        ids = seed.change_id(first), seed.change_id(second)
        session.commit()

    reader = SqlChangeCostReader(factory)
    one, two = (reader.change(workspace_id=WS, change_id=i) for i in ids)
    assert one is not None and two is not None
    assert (one.model_usage.cost_usd, one.rework.cost_usd) == (Decimal("1"), Decimal(0))
    assert (two.model_usage.cost_usd, two.rework.cost_usd) == (Decimal("2"), Decimal(0))


def test_review_is_elapsed_time_from_request_to_decision_never_money(factory) -> None:
    with factory() as session:
        seed = Seed(session)
        reviewed = seed.run(landed_after=timedelta(hours=3))
        unreviewed = seed.run(landed_after=timedelta(hours=3))
        session.add(
            ApprovalRequest(
                workspace_id=WS,
                agent_run_id=reviewed.id,
                gate=ApprovalGate.PR,
                status=ApprovalStatus.APPROVED,
                created_at=T0 + timedelta(hours=1),
                decided_at=T0 + timedelta(hours=2, minutes=30),
            )
        )
        ids = seed.change_id(reviewed), seed.change_id(unreviewed)
        session.commit()

    reader = SqlChangeCostReader(factory)
    review = reader.change(workspace_id=WS, change_id=ids[0]).review  # type: ignore[union-attr]
    assert (review.status, review.elapsed_seconds, review.decided_requests) == ("measured", 5400, 1)
    assert "cost_usd" not in review.model_dump()
    missing = reader.change(workspace_id=WS, change_id=ids[1]).review  # type: ignore[union-attr]
    assert (missing.status, missing.elapsed_seconds) == ("not_measured", None)


def test_ci_compute_is_not_measured_never_zero_and_not_in_the_total(factory) -> None:
    with factory() as session:
        seed = Seed(session)
        run = seed.run(landed_after=timedelta(hours=1))
        seed.cost(run, "2")
        change_id = seed.change_id(run)
        session.commit()

    change = SqlChangeCostReader(factory).change(workspace_id=WS, change_id=change_id)
    assert change is not None
    assert change.ci_compute.status == "not_measured"
    assert change.ci_compute.cost_usd is None
    assert change.total_usd == Decimal("2")


def test_unpriced_usage_is_a_separate_volume_and_flags_the_total(factory) -> None:
    with factory() as session:
        seed = Seed(session)
        run = seed.run(landed_after=timedelta(hours=1))
        seed.cost(run, "2")
        seed.cost(run, "0", priced=False, tokens=1200)
        seed.cost(run, "0", priced=False, tokens=300)
        priced_only = seed.run(landed_after=timedelta(hours=1))
        seed.cost(priced_only, "1")
        ids = seed.change_id(run), seed.change_id(priced_only)
        session.commit()

    reader = SqlChangeCostReader(factory)
    change = reader.change(workspace_id=WS, change_id=ids[0])
    assert change is not None
    assert (change.unpriced.calls, change.unpriced.estimated_tokens) == (2, 1500)
    assert change.excludes_unpriced is True
    assert change.total_usd == Decimal("2")
    clean = reader.change(workspace_id=WS, change_id=ids[1])
    assert clean is not None and clean.excludes_unpriced is False


def test_another_workspaces_change_is_not_found(factory) -> None:
    with factory() as session:
        seed = Seed(session, WS2)
        change_id = seed.change_id(seed.run(landed_after=timedelta(hours=1)))
        session.commit()

    assert SqlChangeCostReader(factory).change(workspace_id=WS, change_id=change_id) is None


def test_per_change_and_undelivered_cost_reconcile_with_cost_per_merged_change(factory) -> None:
    with factory() as session:
        seed = Seed(session)
        task = seed.task()
        landed = seed.run(task=task, landed_after=timedelta(hours=2))
        rework = seed.run(at=T0 + timedelta(days=1), task=task)
        failed = seed.run(at=T0 + timedelta(days=2), status=RunStatus.FAILED)
        other = seed.run(at=T0 + timedelta(days=3), task=seed.task(), landed_after=timedelta(1))
        outside = seed.run(at=SINCE - timedelta(days=5), landed_after=timedelta(hours=1))
        for run, usd in (
            (landed, "3.10000001"),
            (rework, "1.2"),
            (failed, "0.7"),
            (other, "2"),
            (outside, "9"),
        ):
            seed.cost(run, usd)
        seed.cost(failed, "0", priced=False, tokens=10)
        session.commit()

    report = SqlChangeCostReader(factory).report(workspace_id=WS, since=SINCE, until=UNTIL)
    metrics = SqlFactoryMetricsReader(factory).report(
        workspace_id=WS, since=SINCE, until=UNTIL, now=UNTIL
    )

    per_change = sum(
        (c.model_usage.cost_usd or Decimal(0)) + (c.rework.cost_usd or Decimal(0))
        for c in report.changes
    )
    assert per_change + report.undelivered_usd == report.total_usd == Decimal("7.00000001")
    assert metrics.cost_per_merged_change.numerator == pytest.approx(float(report.total_usd))
    assert report.undelivered_usd == Decimal("0.7")
    assert report.excludes_unpriced and report.unpriced.calls == 1


def test_a_project_report_holds_only_that_projects_changes(factory) -> None:
    with factory() as session:
        seed = Seed(session)
        mine = seed.run(task=seed.task(), landed_after=timedelta(hours=1))
        stray = seed.run(landed_after=timedelta(hours=1))
        seed.cost(mine, "1")
        seed.cost(stray, "5")
        project_id, change_id = seed.project_id, seed.change_id(mine)
        session.commit()

    report = SqlChangeCostReader(factory).report(
        workspace_id=WS, project_id=project_id, since=SINCE, until=UNTIL
    )
    assert [c.change_id for c in report.changes] == [change_id]
    assert report.total_usd == Decimal("1")
