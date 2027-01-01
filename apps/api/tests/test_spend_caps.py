"""A spent hard spend cap refuses new agent runs at admission (#230)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_agent import AgentRunner
from scf_agent.testing import ScriptedModelClient, finish_response
from scf_api.db import get_db
from scf_api.main import create_app
from scf_api.observability.audit import AuditLog
from scf_api.routers.agent import get_agent_enqueue, get_agent_runner
from scf_api.services.agent_dispatch import (
    SpendCapRefused,
    create_and_enqueue_run,
    session_analytics,
)
from scf_contracts import AgentObjective
from scf_db.models import AgentRun, Project, Task
from scf_db.models.cost import CostEvent, ModelPrice
from scf_db.models.enums import BudgetPeriod, BudgetScope, CostEventKind
from scf_db.models.obs_analytics import Budget
from scf_obs.cost.meter import UsageMeter
from scf_obs.cost.models import ModelUsage
from scf_obs.cost.pricing import DbPriceBook
from scf_obs.cost.repository import SqlCostLedger

#: conftest's test workspace.
WS = uuid.UUID("00000000-0000-0000-0000-0000000000a1")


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
    project = Project(workspace_id=WS, name="Core", key=f"C{uuid.uuid4().hex[:4]}")
    session.add(project)
    session.flush()
    task = Task(workspace_id=WS, project_id=project.id, key=f"{project.key}-1", title="W")
    session.add(task)
    session.commit()
    return task


def _cap(session: Session, *, amount: str = "10", hard: bool = True, **extra: Any) -> Budget:
    row = Budget(
        workspace_id=WS,
        name="Team cap",
        scope=BudgetScope.PROJECT if extra.get("project_id") else BudgetScope.WORKSPACE,
        period=BudgetPeriod.MONTHLY,
        amount=Decimal(amount),
        currency=extra.pop("currency", "USD"),
        hard_cap=hard,
        **extra,
    )
    session.add(row)
    session.commit()
    return row


def _spend(session: Session, usd: str, *, project_id: uuid.UUID | None = None) -> None:
    session.add(
        CostEvent(
            workspace_id=WS,
            project_id=project_id,
            kind=CostEventKind.COMPLETION,
            provider="anthropic",
            model="claude-opus-5-5",
            prompt_tokens=10,
            completion_tokens=10,
            cost_usd=Decimal(usd),
            request_id=uuid.uuid4().hex,
            occurred_at=datetime.now(UTC),  # an hour ago may be last month, which no cap counts
        )
    )
    session.commit()


def _admit(session: Session, task: Task | None = None, **kwargs: Any) -> list[AgentObjective]:
    sent: list[AgentObjective] = []
    create_and_enqueue_run(
        session,
        workspace_id=WS,
        objective=AgentObjective(objective="x", task_id=task.id if task else None),
        enqueue=sent.append,
        **kwargs,
    )
    return sent


def test_a_runs_row_names_its_task(agent_session: Session) -> None:
    """#652: the board links a task to its runs, and a run moves its task."""
    task = _task(agent_session)
    _admit(agent_session, task)
    _admit(agent_session)
    assert {run.task_id for run in agent_session.scalars(select(AgentRun))} == {task.id, None}


def test_a_spent_hard_cap_refuses_the_run_with_402_naming_the_cap(
    client: TestClient, agent_session: Session, enqueued: list[AgentObjective]
) -> None:
    task = _task(agent_session)
    cap = _cap(agent_session)
    _spend(agent_session, "10.00")

    resp = client.post("/agent/runs", json={"objective": "Do it", "task_id": str(task.id)})

    assert resp.status_code == 402
    assert str(cap.id) in resp.json()["detail"]
    assert resp.json()["detail"].startswith("spend_cap_reached")
    assert enqueued == []
    assert agent_session.scalars(select(AgentRun)).all() == []


def test_the_refusal_is_audited_with_the_cap_its_spend_and_its_limit(
    agent_session: Session,
) -> None:
    cap = _cap(agent_session)
    _spend(agent_session, "12.50")
    audit = AuditLog()

    with pytest.raises(SpendCapRefused):
        _admit(agent_session, audit=audit)

    [entry] = audit.store.query(workspace_id=WS)
    assert entry.action == "agent_run_refused"
    assert entry.metadata["budget_id"] == str(cap.id)
    assert Decimal(entry.metadata["spend"]) == Decimal("12.50")
    assert Decimal(entry.metadata["limit"]) == Decimal("10")
    assert entry.metadata["currency"] == "USD"


def test_a_cap_with_headroom_admits_the_run(agent_session: Session) -> None:
    _cap(agent_session)
    _spend(agent_session, "9.99")
    assert len(_admit(agent_session)) == 1


def test_an_overrun_cap_that_is_not_hard_admits_and_still_reports(agent_session: Session) -> None:
    cap = _cap(agent_session, hard=False)
    _spend(agent_session, "50")

    assert len(_admit(agent_session)) == 1
    status = session_analytics(agent_session).budget_status(workspace_id=WS, budget_id=cap.id)
    assert status.over_budget is True


def test_a_project_cap_refuses_only_runs_in_its_project(agent_session: Session) -> None:
    task = _task(agent_session)
    other = _task(agent_session)
    _cap(agent_session, project_id=task.project_id)
    _spend(agent_session, "10", project_id=task.project_id)

    assert len(_admit(agent_session, other)) == 1
    with pytest.raises(SpendCapRefused):
        _admit(agent_session, task)


def test_a_cap_without_an_exchange_rate_refuses(agent_session: Session) -> None:
    _cap(agent_session, currency="EUR")
    with pytest.raises(SpendCapRefused, match=r"spend_cap_unavailable.*EUR"):
        _admit(agent_session)


class _Broken:
    def list(self, **_: Any) -> list[Any]:
        raise ConnectionError("budget store down")

    def summary(self, **_: Any) -> Any:
        raise ConnectionError("ledger down")


def test_an_unreadable_budget_store_refuses(agent_session: Session) -> None:
    caps = session_analytics(agent_session)
    caps._budgets = _Broken()  # type: ignore[assignment]
    with pytest.raises(SpendCapRefused, match="spend_cap_unavailable"):
        _admit(agent_session, caps=caps)


def test_an_unreadable_ledger_refuses_under_a_hard_cap_only(agent_session: Session) -> None:
    caps = session_analytics(agent_session)
    caps._cost_reader = _Broken()  # type: ignore[assignment]
    _cap(agent_session, hard=False)
    assert len(_admit(agent_session, caps=caps)) == 1, "no hard cap: the ledger is never read"

    _cap(agent_session)
    with pytest.raises(SpendCapRefused, match=r"spend_cap_unavailable.*ledger"):
        _admit(agent_session, caps=caps)


def test_unpriced_usage_counts_toward_no_cap(agent_session: Session) -> None:
    _cap(agent_session, amount="1")
    _spend(agent_session, "0")
    assert len(_admit(agent_session)) == 1
    # Not counted, and the budget says so (#1074), whichever way its spend is read.
    repo = _cap(agent_session, repository="acme/widgets")
    repo.scope = BudgetScope.REPOSITORY
    run = agent_session.scalars(select(AgentRun)).one()
    run.inputs = {**run.inputs, "context": {"repo_full_name": "acme/widgets"}}
    agent_session.scalars(select(CostEvent)).one().agent_run_id = run.id
    agent_session.commit()
    statuses = session_analytics(agent_session).list_budget_statuses(workspace_id=WS)
    assert [(s.unpriced_calls, s.alert) for s in statuses] == [(1, True), (1, True)]


def test_a_refusal_says_which_calls_it_does_not_count(
    agent_session: Session,
) -> None:
    _cap(agent_session, currency="EUR")
    _spend(agent_session, "0")
    with pytest.raises(SpendCapRefused, match="not counted: 1 call"):
        _admit(agent_session)


def test_a_hard_cap_counts_cached_tokens(agent_session: Session) -> None:
    """#1076: a call whose prompt came from the cache spends the cap too."""
    agent_session.add(
        ModelPrice(
            provider="anthropic",
            model="m",
            prompt_usd_per_1k=Decimal("0.002"),
            cache_read_usd_per_1k=Decimal("0.0001"),
            effective_from=datetime(2026, 1, 1, tzinfo=UTC),
        )
    )
    _cap(agent_session, amount="1")
    factory = sessionmaker(bind=agent_session.get_bind(), expire_on_commit=False)
    meter = UsageMeter(ledger=SqlCostLedger(factory), price_book=DbPriceBook(factory))
    for tokens, admitted in ((9_000_000, True), (1_000_000, False)):
        meter.record(
            ModelUsage(
                workspace_id=WS,
                request_id=uuid.uuid4().hex,
                provider="anthropic",
                model="m",
                prompt_tokens=tokens,
                cache_read_tokens=tokens,
                occurred_at=datetime.now(UTC),
            )
        )
        if admitted:
            assert len(_admit(agent_session)) == 1
        else:
            with pytest.raises(SpendCapRefused, match=r"spent 1\.00 of 1\.00"):
                _admit(agent_session)


def test_a_spent_hard_cap_refuses_a_governed_run_before_it_starts(
    client: TestClient, agent_session: Session
) -> None:
    # #898: a governed run went through its gates and stopped only at its first model call.
    from scf_api.services.agent_dispatch import start_governed_run
    from scf_db.models import WorkflowRun as WorkflowRunRow

    task = _task(agent_session)
    cap = _cap(agent_session)
    _spend(agent_session, "10.00")

    resp = client.post("/workflow/runs", json={"task_id": str(task.id)})
    assert resp.status_code == 402, resp.text
    assert str(cap.id) in resp.json()["detail"]
    with pytest.raises(SpendCapRefused, match="spend_cap_reached"):
        start_governed_run(
            agent_session,
            workspace_id=WS,
            objective=AgentObjective(objective="x", task_id=task.id),
            started_by="user:test",
        )
    assert agent_session.scalars(select(WorkflowRunRow)).all() == []
