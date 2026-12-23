"""What the API samples about the platform for Prometheus (#941)."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy.event
from fastapi.testclient import TestClient
from sqlalchemy import Engine, StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.middleware import shutdown
from scf_api.observability.health import HealthSampler
from scf_api.services.approval_repository_db import SqlAlchemyApprovalRepository
from scf_api.services.approval_service import get_approval_service
from scf_api.services.workflow_engine import select_workflow_engine
from scf_approval import ApprovalAuthorizer, ApprovalService, GateRegistry
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    ApprovalRequest,
    ExternalRun,
    Project,
    Task,
    WorkflowRun,
    Workspace,
)
from scf_db.models.enums import RunStatus, WorkflowState
from scf_obs.metrics import RecordingMetrics, render_prometheus, reset_metrics, set_metrics

WS = uuid.UUID("00000000-0000-0000-0000-000000094100")


@pytest.fixture
def engine() -> Iterator[Engine]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Workspace(id=WS, name="A", slug="a941"))
        session.commit()
    yield engine
    engine.dispose()


@pytest.fixture
def metrics() -> Iterator[RecordingMetrics]:
    metrics = RecordingMetrics(service="scf-api")
    set_metrics(metrics)
    yield metrics
    reset_metrics()


@pytest.fixture
def sampler(
    engine: Engine, metrics: RecordingMetrics, monkeypatch: pytest.MonkeyPatch
) -> HealthSampler:
    monkeypatch.setenv("WORKFLOW_ENGINE_BACKEND", "postgres_fsm")
    sampler = HealthSampler(metrics, engine)
    monkeypatch.setattr(sampler, "_redis", lambda: None)
    monkeypatch.setattr(sampler, "_celery_workers", lambda: None)
    return sampler


def _run(engine: Engine, status: RunStatus, **fields: object) -> uuid.UUID:
    with Session(engine) as session:
        run = AgentRun(workspace_id=WS, status=status, **fields)
        session.add(run)
        session.commit()
        return run.id


def test_open_runs_are_counted_with_the_age_of_the_oldest(
    engine: Engine, metrics: RecordingMetrics, sampler: HealthSampler
) -> None:
    now = datetime.now(UTC)
    for minutes in (1, 20):
        _run(engine, RunStatus.PENDING, created_at=now - timedelta(minutes=minutes))
    old = now - timedelta(hours=9)
    _run(engine, RunStatus.RUNNING, created_at=old, started_at=now - timedelta(hours=4))

    sampler.sample()

    assert metrics.gauge_value("scf_runs_open", state="pending") == 2
    assert metrics.gauge_value("scf_run_oldest_seconds", state="pending") == pytest.approx(1200, 1)
    assert metrics.gauge_value("scf_runs_open", state="running") == 1
    # Since it started: the hours it was queued are not the run's.
    assert metrics.gauge_value("scf_run_oldest_seconds", state="running") == pytest.approx(14400, 1)
    assert metrics.gauge_value("scf_dependency_up", dependency="database") == 1


@pytest.mark.parametrize(
    ("parked", "age"),
    [
        ({}, 0),
        ({"repo": "acme/widgets", "base_commit": "a" * 40}, 0),
        ({"repo": "acme/widgets"}, 1200),  # SCF's worker has yet to prepare it
    ],
)
def test_a_run_waiting_for_an_external_runner_does_not_age_the_queue(
    engine: Engine,
    metrics: RecordingMetrics,
    sampler: HealthSampler,
    parked: dict[str, str],
    age: int,
) -> None:
    waiting = datetime.now(UTC) - timedelta(minutes=20)
    run_id = _run(engine, RunStatus.PENDING, created_at=waiting)
    with Session(engine) as session:
        session.add(
            ExternalRun(workspace_id=WS, agent_run_id=run_id, started_by=uuid.uuid4(), **parked)
        )
        session.commit()

    sampler.sample()

    assert metrics.gauge_value("scf_runs_open", state="pending") == 1
    assert metrics.gauge_value("scf_run_oldest_seconds", state="pending") == pytest.approx(age, 1)


def test_a_workflow_waiting_for_a_person_is_not_stuck(
    engine: Engine, metrics: RecordingMetrics, sampler: HealthSampler
) -> None:
    now = datetime.now(UTC)
    with Session(engine) as session:
        project = Project(workspace_id=WS, name="P", key="P")
        session.add(project)
        session.flush()
        for number, (state, hours) in enumerate(
            ((WorkflowState.AWAITING_REVIEW, 50), (WorkflowState.EXECUTING, 2))
        ):
            task = Task(workspace_id=WS, project_id=project.id, key=f"P-{number}", title="t")
            session.add(task)
            session.flush()
            session.add(
                WorkflowRun(
                    workspace_id=WS,
                    task_id=task.id,
                    status=RunStatus.RUNNING,
                    current_state=state.value,
                    updated_at=now - timedelta(hours=hours),
                )
            )
        session.commit()

    sampler.sample()

    assert metrics.gauge_value("scf_run_oldest_seconds", state="workflow") == pytest.approx(7200, 1)


def test_each_run_that_ends_is_counted_once(
    engine: Engine, metrics: RecordingMetrics, sampler: HealthSampler
) -> None:
    assert metrics.counter_value("scf_runs_ended_total", outcome="failed") == 0
    now = datetime.now(UTC)
    times = {"started_at": now + timedelta(seconds=30), "completed_at": now + timedelta(seconds=40)}
    _run(engine, RunStatus.SUCCEEDED, created_at=now, **times)
    _run(
        engine,
        RunStatus.ESCALATED,
        created_at=now,
        output={"stop_reason": "model_refused"},
        **times,
    )
    _run(engine, RunStatus.FAILED, created_at=now + timedelta(seconds=1))  # never enqueued
    _run(engine, RunStatus.FAILED, role="reviewer", completed_at=now)
    yesterday = now - timedelta(days=1)
    _run(engine, RunStatus.FAILED, created_at=yesterday, completed_at=yesterday)

    sampler.sample()
    sampler.sample()

    ended = {
        dict(labels)["outcome"]: count
        for labels, count in metrics.counters["scf_runs_ended_total"].items()
        if count
    }
    assert ended == {"succeeded": 1, "refused": 1, "failed": 1}
    assert metrics.histogram_totals("scf_run_start_delay_seconds") == (2, 60)
    assert metrics.counter_value("scf_agent_runs_total") == 3


def test_a_run_still_going_counts_as_started(
    engine: Engine, metrics: RecordingMetrics, sampler: HealthSampler
) -> None:
    now = datetime.now(UTC)
    _run(engine, RunStatus.RUNNING, created_at=now, started_at=now + timedelta(seconds=5))
    sampler.sample()
    sampler.sample()
    assert metrics.histogram_totals("scf_run_start_delay_seconds") == (1, 5)


@pytest.fixture
def client(engine: Engine) -> TestClient:
    """The app over ``engine``, with its approvals stored there too."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    approvals = ApprovalService(
        SqlAlchemyApprovalRepository(factory), GateRegistry(), ApprovalAuthorizer()
    )

    def db() -> Iterator[Session]:
        with factory() as session:
            yield session

    app = create_app()
    app.dependency_overrides[get_db] = db
    app.dependency_overrides[get_approval_service] = lambda: approvals
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=uuid.uuid4(),
        workspace_id=WS,
        role=UserRole.MEMBER,
        email="member@scf.test",
        auth_method="test",
        scopes=["*"],
    )
    return TestClient(app)


def _workflow(engine: Engine, client: TestClient, *events: str) -> str:
    """A workflow run started through the API and moved by ``events``."""
    with Session(engine) as session:
        project = Project(workspace_id=WS, name="P", key=f"P{uuid.uuid4().hex[:4]}")
        session.add(project)
        session.flush()
        task = Task(workspace_id=WS, project_id=project.id, key=f"{project.key}-1", title="t")
        session.add(task)
        session.commit()
        task_id = task.id
    started = client.post("/workflow/runs", json={"task_id": str(task_id)})
    assert started.status_code == 201, started.text
    run_id: str = started.json()["id"]
    for event in events:
        moved = client.post(f"/workflow/runs/{run_id}/transition", json={"event": event})
        assert moved.status_code == 200, moved.text
    return run_id


def _counted(metrics: RecordingMetrics, name: str) -> dict[tuple[str, ...], float]:
    series = metrics.counters[name].items()
    return {tuple(value for _, value in labels): count for labels, count in series if count}


def test_a_workflow_run_that_ends_is_counted_once_under_a_shipped_name(
    engine: Engine, metrics: RecordingMetrics, sampler: HealthSampler, client: TestClient
) -> None:
    _workflow(engine, client)  # still open
    shipped, own = (uuid.UUID(_workflow(engine, client)) for _ in range(2))
    with Session(engine) as session:
        workflows = select_workflow_engine(session=session, workspace_id=WS)
        for run_id in (shipped, own):
            workflows.cancel(run_id, actor="user:1", reason="not needed")
        session.get_one(WorkflowRun, own).workflow_name = "acme-billing-hotfix"
        session.commit()

    sampler.sample()
    sampler.sample()

    # A workspace names its own workflows: the name is no label.
    assert _counted(metrics, "scf_workflow_runs_total") == {
        ("default_feature", "cancelled"): 1,
        ("custom", "cancelled"): 1,
    }
    assert metrics.histogram_totals("scf_task_duration_seconds")[0] == 2
    assert "acme" not in render_prometheus(metrics)


def test_an_approval_that_is_decided_is_counted_once(
    engine: Engine, metrics: RecordingMetrics, sampler: HealthSampler, client: TestClient
) -> None:
    to_review = ("generate_spec_draft", "gather_clarifications", "submit_spec_for_review")
    _workflow(engine, client, *to_review)  # left undecided
    run_id = _workflow(engine, client, *to_review)
    with Session(engine) as session:
        gate = session.scalars(
            select(ApprovalRequest.id).where(ApprovalRequest.subject_id == uuid.UUID(run_id))
        ).one()
    decided = client.post(f"/approvals/{gate}/decision", json={"decision": "approve"})
    assert decided.status_code == 200, decided.text

    sampler.sample()
    sampler.sample()

    assert _counted(metrics, "scf_approval_decisions_total") == {("spec", "approved"): 1}


def test_a_dependency_that_fails_is_down_and_the_rest_is_still_sampled(
    metrics: RecordingMetrics, sampler: HealthSampler, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> None:
        raise ConnectionError("redis://:hunter2@redis")

    asked: list[str] = []
    monkeypatch.setattr(sampler, "_redis", broken)
    monkeypatch.setattr(sampler, "_celery_workers", lambda: asked.append("ping"))
    before = time.time()

    sampler.sample()

    assert metrics.gauge_value("scf_dependency_up", dependency="redis") == 0
    assert metrics.gauge_value("scf_dependency_up", dependency="database") == 1
    assert metrics.gauge_value("scf_dependency_up", dependency="temporal") is None  # not in use
    assert asked == []  # Celery would keep retrying the dead broker
    assert (metrics.gauge_value("scf_health_sampled_at_seconds") or 0) >= before


def test_requests_are_counted_by_code_and_probes_are_not(metrics: RecordingMetrics) -> None:
    app = create_app()
    set_metrics(metrics)  # create_app installs the environment's own

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError

    client = TestClient(app, raise_server_exceptions=False)
    assert [client.get(p).status_code for p in ("/", "/nowhere", "/boom", "/health")] == [
        200, 404, 500, 200,
    ]  # fmt: skip
    counted = metrics.counters["scf_http_requests_total"]
    assert {dict(labels)["code"]: n for labels, n in counted.items()} == {
        "200": 1, "404": 1, "500": 1,
    }  # fmt: skip


def test_the_sampler_runs_only_where_metrics_are_scraped(
    metrics: RecordingMetrics, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SCF_METRICS_PORT", raising=False)
    assert shutdown.start_health_sampler("sqlite://") is None

    monkeypatch.setenv("SCF_METRICS_PORT", "9100")
    monkeypatch.setattr(HealthSampler, "start", lambda _self: None)
    assert shutdown.start_health_sampler("sqlite://") is not None
    # Zeros from the start: the first failed run must read as an increase.
    page = render_prometheus(metrics)
    assert 'scf_runs_ended_total{outcome="failed"} 0' in page
    assert 'scf_run_start_delay_seconds_bucket{le="120"} 0' in page

    reset_metrics()
    assert shutdown.start_health_sampler("sqlite://") is None


def test_the_last_backup_is_read_from_the_settings_of_the_database(
    engine: Engine, metrics: RecordingMetrics, sampler: HealthSampler
) -> None:
    left = {"scf.backup_ok": None, "scf.backup_due": None}

    @sqlalchemy.event.listens_for(engine, "connect")
    def _connect(connection: Any, _record: object) -> None:
        connection.create_function("current_setting", 2, lambda name, _missing_ok: left[name])

    engine.dispose()
    with Session(engine) as session:
        sampler._backups(session)
        assert "\nscf_backup" not in render_prometheus(metrics)
        left.update({"scf.backup_ok": "0", "scf.backup_due": "1800000000"})
        sampler._backups(session)
    page = render_prometheus(metrics).splitlines()
    assert {"scf_backup_ok 0.0", "scf_backup_due_timestamp_seconds 1800000000.0"} <= set(page)
