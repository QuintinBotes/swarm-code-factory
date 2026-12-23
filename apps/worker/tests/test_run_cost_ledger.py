"""An agent run's model calls land in the cost ledger (#467).

Drives the worker's Celery task body over an in-memory SQLite database with a
scripted model reporting a model id and token usage, then reads ``cost_event``
back directly and through the API's cost route.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

import scf_worker.agent_runner as agent_runner_module
from scf_agent.testing import ScriptedModelClient, finish_response, tool_response
from scf_agent.tools import ToolRegistry, ToolResult
from scf_contracts import ModelRequest, ModelResponse, ModelStreamEvent, TokenUsage, UserRole
from scf_db.base import Base
from scf_db.models import AgentRun, CostEvent, ModelPrice, Project, Task, Workspace
from scf_obs.cost.meter import UsageMeter
from scf_obs.cost.models import CostRecord, ModelUsage
from scf_obs.cost.repository import SqlCostLedger, SqlCostReader
from scf_obs.metrics import RecordingMetrics
from scf_worker.agent_runner import run_agent_task
from scf_worker.observability import build_usage_meter
from scf_worker.reliability import InMemoryDedupBackend, set_dedup_backend

PRICED = "claude-sonnet-4-5"


@pytest.fixture
def factory() -> sessionmaker[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False, class_=Session)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, factory: sessionmaker[Session]):
    monkeypatch.setenv("SCF_MODEL_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setattr(agent_runner_module, "create_session_factory", lambda: factory)
    set_dedup_backend(InMemoryDedupBackend())
    yield
    set_dedup_backend(None)


@pytest.fixture
def seeded(factory: sessionmaker[Session]) -> dict[str, uuid.UUID]:
    with factory() as session:
        workspace = Workspace(name="Acme", slug=f"acme-{uuid.uuid4().hex[:6]}")
        session.add(workspace)
        session.flush()
        project = Project(workspace_id=workspace.id, name="Core", key="CORE")
        session.add(project)
        session.flush()
        task = Task(workspace_id=workspace.id, project_id=project.id, key="CORE-1", title="t")
        session.add(task)
        session.flush()
        run = AgentRun(workspace_id=workspace.id, task_id=task.id)
        # $3 / $15 per 1k tokens: 100 in + 20 out is 0.3 + 0.3 = 0.6 USD a call.
        price = ModelPrice(
            provider="anthropic",
            model=PRICED,
            kind="completion",
            prompt_usd_per_1k=Decimal(3),
            completion_usd_per_1k=Decimal(15),
            effective_from=datetime.now(UTC) - timedelta(days=1),
        )
        session.add_all([run, price])
        session.commit()
        return {"ws": workspace.id, "project": project.id, "task": task.id, "run": run.id}


class _SpyMeter:
    """The real meter, keeping each usage it was handed."""

    def __init__(self, inner: UsageMeter) -> None:
        self.inner = inner
        self.usages: list[ModelUsage] = []

    def record(self, usage: ModelUsage) -> CostRecord:
        self.usages.append(usage)
        return self.inner.record(usage)


class _Provider:
    """A provider's client as the worker resolves one: not the scripted fallback."""

    def __init__(self, responses: list[ModelResponse]) -> None:
        self._scripted = ScriptedModelClient(responses)

    def complete(self, request: ModelRequest) -> ModelResponse:
        return self._scripted.complete(request)

    def stream(self, request: ModelRequest) -> Iterator[ModelStreamEvent]:
        return self._scripted.stream(request)


def _turns(model: str | None = PRICED, usage: TokenUsage | None = None) -> list[ModelResponse]:
    """Three model calls: two tool calls, then finish."""
    usage = usage if usage is not None else TokenUsage(input_tokens=100, output_tokens=20)
    calls = [tool_response("echo"), tool_response("echo"), finish_response("done")]
    return [c.model_copy(update={"model": model, "usage": usage}) for c in calls]


def _run(
    monkeypatch: pytest.MonkeyPatch,
    seeded: dict[str, uuid.UUID],
    meter: Any,
    responses: list[ModelResponse],
    *,
    scripted: bool = False,
) -> dict[str, Any]:
    model = ScriptedModelClient(responses) if scripted else _Provider(responses)
    monkeypatch.setattr(agent_runner_module, "_resolve_model_client", lambda c: c or model)
    monkeypatch.setattr(agent_runner_module, "process_usage_meter", lambda: meter)
    registry = ToolRegistry()
    registry.add("echo", lambda args: ToolResult(ok=True, output="echoed"))
    build = agent_runner_module.build_agent_runner
    monkeypatch.setattr(
        agent_runner_module,
        "build_agent_runner",
        lambda **kwargs: build(**{**kwargs, "tools": registry}),
    )
    return run_agent_task(
        {
            "objective": "do the thing",
            "task_id": str(seeded["task"]),
            "context": {"agent_run_id": str(seeded["run"]), "workspace_id": str(seeded["ws"])},
        }
    )


def _rows(factory: sessionmaker[Session]) -> list[CostEvent]:
    with factory() as session:
        return list(session.scalars(select(CostEvent)))


def test_each_model_call_of_a_run_is_one_priced_cost_event(
    monkeypatch: pytest.MonkeyPatch, factory, seeded
) -> None:
    """AC-1: N calls leave N rows with the run id, model, tokens and priced cost."""
    result = _run(monkeypatch, seeded, build_usage_meter(factory), _turns())

    assert result["status"] == "succeeded"
    rows = _rows(factory)
    assert len(rows) == 3
    for row in rows:
        assert row.workspace_id == seeded["ws"]
        assert row.agent_run_id == seeded["run"]
        assert (row.task_id, row.project_id) == (seeded["task"], seeded["project"])
        assert (row.provider, row.model) == ("anthropic", PRICED)
        assert (row.prompt_tokens, row.completion_tokens) == (100, 20)
        assert row.cost_usd == Decimal("0.6")
        assert row.price_id is not None
    assert len({row.request_id for row in rows}) == 3


def test_a_runs_cached_tokens_are_on_its_cost_events(
    monkeypatch: pytest.MonkeyPatch, factory, seeded
) -> None:
    """#1076: with no cache price, a read costs $3 per 1k and a write $3.75."""
    usage = TokenUsage(input_tokens=100, cache_read_tokens=60, cache_write_tokens=40)
    _run(monkeypatch, seeded, build_usage_meter(factory), _turns(usage=usage))
    for row in _rows(factory):
        assert (row.prompt_tokens, row.cache_read_tokens, row.cache_write_tokens) == (100, 60, 40)
        assert row.cost_usd == Decimal("0.33")


def test_recording_the_same_call_again_adds_no_row(
    monkeypatch: pytest.MonkeyPatch, factory, seeded
) -> None:
    """AC-2: the call's request id makes a repeated record of it a no-op."""
    spy = _SpyMeter(build_usage_meter(factory))
    _run(monkeypatch, seeded, spy, _turns())

    again = spy.inner.record(spy.usages[0])
    assert again.deduplicated is True
    assert len(_rows(factory)) == 3


class _BrokenLedger(SqlCostLedger):
    def upsert_event(self, usage, *, cost, price_id):
        raise RuntimeError("ledger down")


def test_a_ledger_failure_is_logged_and_counted_and_the_run_completes(
    monkeypatch: pytest.MonkeyPatch, factory, seeded, caplog: pytest.LogCaptureFixture
) -> None:
    """AC-3: a failed write never aborts the run."""
    metrics = RecordingMetrics(service="scf-worker")
    meter = build_usage_meter(factory, ledger=_BrokenLedger(factory), metrics=metrics)
    with caplog.at_level(logging.ERROR):
        result = _run(monkeypatch, seeded, meter, _turns())

    assert result["status"] == "succeeded"
    assert metrics.counter_value("scf_cost_emit_failures_total", reason="ledger") == 3
    assert "cost ledger write failed" in caplog.text
    assert _rows(factory) == []


def test_an_unpriced_model_is_recorded_unpriced_and_costs_nothing(
    monkeypatch: pytest.MonkeyPatch, factory, seeded
) -> None:
    """AC-4: a local CLI's call (no price, no tokens) is a row that adds no money."""
    _run(monkeypatch, seeded, build_usage_meter(factory), _turns("local-cli:claude", TokenUsage()))

    rows = _rows(factory)
    assert len(rows) == 3
    assert all(r.price_id is None and r.cost_usd == 0 for r in rows)
    assert {r.model for r in rows} == {"local-cli:claude"}
    # #1074: the cost page can say so.
    summary = SqlCostReader(factory).summary(
        workspace_id=rows[0].workspace_id,
        scope="workspace",
        scope_id=rows[0].workspace_id,
        group_by="model",
        frm=None,
        to=None,
    )
    assert (summary.unpriced_calls, summary.buckets[0].unpriced_calls) == (3, 3)


def test_canned_scripted_output_calls_no_model_and_records_nothing(
    monkeypatch: pytest.MonkeyPatch, factory, seeded
) -> None:
    _run(monkeypatch, seeded, build_usage_meter(factory), _turns(), scripted=True)
    assert _rows(factory) == []


def test_a_runs_cost_reads_back_through_the_cost_route(
    monkeypatch: pytest.MonkeyPatch, factory, seeded
) -> None:
    """AC-5: one run through the worker, its cost read back through ``GET /tasks/{id}/cost``."""
    from scf_api.deps import Principal, get_current_principal
    from scf_api.main import create_app
    from scf_api.routers import cost as cost_router

    _run(monkeypatch, seeded, build_usage_meter(factory), _turns())

    monkeypatch.setattr(cost_router, "get_session_factory", lambda: factory)
    app = create_app()
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=uuid.uuid4(),
        workspace_id=seeded["ws"],
        role=UserRole.VIEWER,
        email="cost-test@scf.local",
        auth_method="test",
        scopes=["*"],
    )
    with TestClient(app) as client:
        body = client.get(f"/tasks/{seeded['task']}/cost").json()

    assert Decimal(str(body["total_cost_usd"])) == Decimal("1.8")
    assert (body["total_prompt_tokens"], body["total_completion_tokens"]) == (300, 60)
