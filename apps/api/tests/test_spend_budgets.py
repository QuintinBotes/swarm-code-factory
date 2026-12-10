"""Spend budgets an admin sets, and the automatic runs they hold (#626)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import scf_api.services.observability_analytics_service as analytics_module
from scf_api.db import get_db
from scf_api.deps import Principal
from scf_api.main import create_app
from scf_api.services.agent_dispatch import (
    SERVER_OWNED_CONTEXT,
    SpendCapRefused,
    create_and_enqueue_run,
    session_analytics,
)
from scf_contracts import AgentObjective, UserRole
from scf_db.models import (
    AgentRun,
    AuditLog,
    Budget,
    Project,
    RepositoryConnection,
    RunStatus,
    Task,
    User,
    Workspace,
)
from scf_db.models.cost import CostEvent
from scf_db.models.enums import BudgetBreach, BudgetPeriod, BudgetScope, CostEventKind
from scf_obs.analytics.budgets import next_period

#: conftest's test workspace.
WS = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
URL = "/observability/analytics/budgets"
REPO = "acme/app"


@pytest.fixture
def client_for(
    agent_session: Session, authenticate_app: Callable[..., FastAPI]
) -> Callable[..., TestClient]:
    agent_session.add(RepositoryConnection(workspace_id=WS, repo_id=REPO, name=REPO))
    agent_session.commit()

    def _make(role: UserRole = UserRole.ADMIN, workspace_id: uuid.UUID = WS) -> TestClient:
        user = User(workspace_id=workspace_id, email=f"{uuid.uuid4().hex}@x.test", role=role)
        agent_session.add(user)
        agent_session.commit()
        app = create_app()
        authenticate_app(
            app,
            Principal(
                user_id=user.id,
                workspace_id=workspace_id,
                role=role,
                email="test@scf.local",
                auth_method="test",
                scopes=["*"],
            ),
        )

        def _get_db() -> Iterator[Session]:
            yield agent_session

        app.dependency_overrides[get_db] = _get_db
        return TestClient(app)

    return _make


# --------------------------------------------------------------------------- #
# Criterion 1: the routes                                                      #
# --------------------------------------------------------------------------- #


def test_an_admin_adds_edits_and_removes_a_budget_and_each_is_audited(
    agent_session: Session, client_for: Callable[..., TestClient]
) -> None:
    client = client_for()
    body = {"name": "Night shift", "amount": "25.00", "automatic_only": True, "on_breach": "ask"}

    created = client.post(URL, json=body)
    assert created.status_code == 201, created.text
    budget = created.json()
    assert (budget["scope"], budget["period"], budget["currency"]) == (
        "workspace",
        "monthly",
        "USD",
    )
    assert (budget["automatic_only"], budget["on_breach"], budget["hard_cap"]) == (
        True,
        "ask",
        False,
    )

    edited = client.put(
        f"{URL}/{budget['id']}",
        json={"name": "App", "amount": "40", "scope": "repository", "repository": REPO},
    )
    assert edited.status_code == 200, edited.text
    # A replacement: what the body leaves out takes its default.
    assert (edited.json()["repository"], edited.json()["automatic_only"]) == (REPO, False)
    row = agent_session.scalars(select(Budget)).one()
    assert (row.scope, row.amount) == (BudgetScope.REPOSITORY, Decimal("40"))

    assert client.delete(f"{URL}/{budget['id']}").status_code == 204
    assert agent_session.scalars(select(Budget)).all() == []
    audited = agent_session.scalars(select(AuditLog).order_by(AuditLog.seq)).all()
    assert [a.action for a in audited] == ["budget.created", "budget.updated", "budget.deleted"]
    assert all(str(a.target_id) == budget["id"] for a in audited)
    assert Decimal(audited[1].details["amount"]) == 40


def test_only_an_admin_may(agent_session: Session, client_for: Callable[..., TestClient]) -> None:
    budget = _budget(agent_session)
    body = {"name": "x", "amount": "1"}
    for role in (UserRole.MEMBER, UserRole.VIEWER):
        client = client_for(role)
        assert client.post(URL, json=body).status_code == 403
        assert client.put(f"{URL}/{budget.id}", json=body).status_code == 403
        assert client.delete(f"{URL}/{budget.id}").status_code == 403


def test_another_workspaces_budget_and_project_are_not_found(
    agent_session: Session, client_for: Callable[..., TestClient]
) -> None:
    ours = _budget(agent_session)
    theirs = Workspace(name="Other", slug="other")
    agent_session.add(theirs)
    agent_session.commit()
    client = client_for(workspace_id=theirs.id)
    project = {
        "name": "x",
        "amount": "1",
        "scope": "project",
        "project_id": str(_task(agent_session).project_id),
    }

    assert client.put(f"{URL}/{ours.id}", json={"name": "x", "amount": "1"}).status_code == 404
    assert client.delete(f"{URL}/{ours.id}").status_code == 404
    assert client.post(URL, json=project).status_code == 404


@pytest.mark.parametrize(
    "extra",
    [
        {"amount": "0"},
        {"amount": "-1"},
        {"currency": "dollars"},
        {"on_breach": "explode"},
        {"scope": "project"},
        {"scope": "repository"},
        {"scope": "repository", "repository": "acme/not-connected"},
        {"repository": REPO},
        {"hard_cap": True, "automatic_only": True},
        {"unknown": 1},
    ],
)
def test_a_budget_that_makes_no_sense_is_refused(
    client_for: Callable[..., TestClient], extra: dict[str, Any]
) -> None:
    body = {"name": "x", "amount": "1"} | extra
    assert client_for().post(URL, json=body).status_code == 422


# --------------------------------------------------------------------------- #
# Criteria 2 and 3: automatic runs                                             #
# --------------------------------------------------------------------------- #


def _budget(session: Session, amount: str = "10", **extra: Any) -> Budget:
    values = {"name": "cap", "hard_cap": False} | extra
    row = Budget(workspace_id=WS, amount=Decimal(amount), **values)
    session.add(row)
    session.commit()
    return row


def _task(session: Session) -> Task:
    project = Project(workspace_id=WS, name="Core", key=f"C{uuid.uuid4().hex[:4]}")
    session.add(project)
    session.flush()
    task = Task(workspace_id=WS, project_id=project.id, key=f"{project.key}-1", title="W")
    session.add(task)
    session.commit()
    return task


def _run(
    session: Session,
    usd: str,
    *,
    automatic: bool = True,
    repo: str = REPO,
    task: Task | None = None,
    status: RunStatus = RunStatus.SUCCEEDED,
    at: datetime | None = None,
) -> None:
    """A run that spent ``usd``."""
    at = at or datetime.now(UTC)
    run = AgentRun(
        workspace_id=WS,
        status=status,
        task_id=task.id if task else None,
        inputs={"context": {"repo_full_name": repo, "automatic": automatic}},
        created_at=at,
    )
    session.add(run)
    session.flush()
    session.add(
        CostEvent(
            workspace_id=WS,
            agent_run_id=run.id,
            task_id=run.task_id,
            project_id=task.project_id if task else None,
            kind=CostEventKind.COMPLETION,
            provider="anthropic",
            model="m",
            cost_usd=Decimal(usd),
            request_id=uuid.uuid4().hex,
            occurred_at=at,
        )
    )
    session.commit()


def _hold(session: Session, **scope: Any) -> Any:
    return session_analytics(session).automatic_start_hold(workspace_id=WS, **scope)


def test_an_automatic_budget_counts_and_holds_only_automatic_runs(agent_session: Session) -> None:
    budget = _budget(agent_session, automatic_only=True)
    _run(agent_session, "50", automatic=False)
    assert _hold(agent_session) is None

    _run(agent_session, "10")
    hold = _hold(agent_session)
    assert hold is not None and hold.action == "pause"
    assert str(budget.id) in hold.reason and "of 10.00 USD" in hold.reason
    # A person still starts one.
    create_and_enqueue_run(
        agent_session,
        workspace_id=WS,
        objective=AgentObjective(objective="x"),
        enqueue=lambda _: None,
    )


def test_a_start_that_would_take_the_period_over_the_budget_is_held(
    agent_session: Session,
) -> None:
    """Criterion 3: the spend so far is under the budget; one more run is not."""
    budget = _budget(agent_session, automatic_only=True)
    _run(agent_session, "4")
    assert _hold(agent_session) is None  # 4 spent and 4 expected of 10
    _run(agent_session, "4")
    hold = _hold(agent_session)
    assert hold is not None and "12.00 of 10.00 USD" in hold.reason
    assert hold.resumes_at == next_period("monthly", datetime.now(UTC))

    budget.amount = Decimal("12")  # exactly what is projected does not exceed it
    agent_session.commit()
    assert _hold(agent_session) is None


def test_runs_still_going_count_at_what_they_are_expected_to_cost(agent_session: Session) -> None:
    _budget(agent_session, "14", automatic_only=True)
    _run(agent_session, "4")
    _run(agent_session, "1", status=RunStatus.RUNNING)
    assert _hold(agent_session) is None  # 5 spent, 3 left of the one going, 4 more: 12
    _run(agent_session, "0", status=RunStatus.RUNNING)
    assert _hold(agent_session) is not None  # and 4 for the one just started: 16


def test_the_next_period_starts_from_nothing(
    agent_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _budget(agent_session, automatic_only=True)
    _run(agent_session, "12")
    hold = _hold(agent_session)
    assert hold is not None

    class NextPeriod(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return hold.resumes_at + timedelta(seconds=1)

    monkeypatch.setattr(analytics_module, "datetime", NextPeriod)
    agent_session.scalars(select(Budget)).one().amount = Decimal("13")
    agent_session.commit()
    assert _hold(agent_session) is None  # nothing spent, and one run of 12 expected


def test_every_budget_that_covers_the_run_holds_it(agent_session: Session) -> None:
    task = _task(agent_session)
    _run(agent_session, "6", task=task)
    for extra, covered, other in (
        (
            {"scope": BudgetScope.REPOSITORY, "repository": REPO},
            {"repository": REPO},
            {"repository": "acme/web"},
        ),
        (
            {"scope": BudgetScope.PROJECT, "project_id": task.project_id},
            {"project_id": task.project_id},
            {"project_id": uuid.uuid4()},
        ),
        ({"scope": BudgetScope.CHANGE}, {"task_id": task.id}, {"task_id": uuid.uuid4()}),
        ({}, {}, None),
    ):
        # Any budget holds automatic runs, not only one for them alone.
        budget = _budget(agent_session, "6", on_breach=BudgetBreach.ASK, **extra)
        hold = _hold(agent_session, **covered)
        assert hold is not None and hold.action == "ask", extra
        if other is not None:
            assert _hold(agent_session, **other) is None, extra
        agent_session.delete(budget)
        agent_session.commit()


def test_asking_a_person_wins_over_a_pause(agent_session: Session) -> None:
    _run(agent_session, "20")
    _budget(agent_session, name="month")
    _budget(agent_session, name="day", period=BudgetPeriod.DAILY, on_breach=BudgetBreach.ASK)
    hold = _hold(agent_session)
    assert hold is not None and hold.action == "ask" and "'day'" in hold.reason


def test_a_budget_that_cannot_be_read_or_compared_asks_a_person(
    agent_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    budget = _budget(agent_session, currency="EUR")
    hold = _hold(agent_session)
    assert hold is not None and hold.action == "ask" and "no exchange rate" in hold.reason

    budget.currency = "USD"
    agent_session.commit()
    service = session_analytics(agent_session)

    def broken(**_: Any) -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(service._run_spend, "runs", broken)
    hold = service.automatic_start_hold(workspace_id=WS)
    assert hold is not None and hold.reason.startswith("budget_unavailable")
    monkeypatch.setattr(service._budgets, "list", broken)
    hold = service.automatic_start_hold(workspace_id=WS)
    assert hold is not None and hold.action == "ask"


def test_a_caller_cannot_say_who_started_a_run() -> None:
    assert "automatic" in SERVER_OWNED_CONTEXT


# --------------------------------------------------------------------------- #
# Hard caps on a repository and on each change                                 #
# --------------------------------------------------------------------------- #


def test_a_hard_cap_on_a_change_or_a_repository_refuses_only_its_runs(
    agent_session: Session,
) -> None:
    agent_session.add(RepositoryConnection(workspace_id=WS, repo_id=REPO, name=REPO))
    task, other = _task(agent_session), _task(agent_session)
    _run(agent_session, "10", task=task, automatic=False)
    analytics = session_analytics(agent_session)
    change = _budget(agent_session, hard_cap=True, scope=BudgetScope.CHANGE)

    def refused(**run: Any) -> bool:
        kept = {"project_id": None} | run
        return analytics.hard_cap_refusal(workspace_id=WS, **kept) is not None

    assert refused(task_id=task.id) and not refused(task_id=other.id) and not refused()
    with pytest.raises(SpendCapRefused, match="spend_cap_reached"):
        create_and_enqueue_run(
            agent_session,
            workspace_id=WS,
            objective=AgentObjective(objective="x", task_id=task.id),
            enqueue=lambda _: None,
        )

    agent_session.delete(change)
    _budget(agent_session, hard_cap=True, scope=BudgetScope.REPOSITORY, repository=REPO)
    assert refused(repository="Acme/App") and not refused(repository="acme/web") and not refused()


# --------------------------------------------------------------------------- #
# Criterion 4: the inbox's source                                              #
# --------------------------------------------------------------------------- #


def test_a_budget_over_its_cap_or_projected_over_it_is_listed(agent_session: Session) -> None:
    _budget(agent_session, "100", name="roomy", automatic_only=True)
    _budget(agent_session, "7", name="projected", automatic_only=True)
    _budget(agent_session, "3", name="repository", scope=BudgetScope.REPOSITORY, repository=REPO)
    _budget(agent_session, "3", name="change", scope=BudgetScope.CHANGE)
    _run(agent_session, "4", task=_task(agent_session))

    listed = session_analytics(agent_session).over_cap(workspace_id=WS)

    reasons = {budget.name: reason for budget, reason in listed}
    assert set(reasons) == {"projected", "repository", "change"}
    assert reasons["projected"].startswith("budget_pause")
    assert reasons["change"].startswith("over_budget: spent 4.00 of 3.00")
