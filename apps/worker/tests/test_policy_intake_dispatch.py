"""End-to-end intake decisions using the real queue, rule executor and run stores."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import test_pm_dispatch as base
import test_pm_dispatch_queue as queue
from sqlalchemy import select

from scf_api.services import autonomy
from scf_contracts.automation import AutomationTriggerEnvelope, IntakeSource
from scf_contracts.run_context import CHECKS_KEY
from scf_db.models import (
    AgentRun,
    AuditLog,
    AutomationRule,
    FactoryPause,
    RepositoryConnection,
    Task,
    Workspace,
)
from scf_db.models.enums import RunStatus, TaskStatus
from scf_db.models.factory_pause import FactoryStop
from scf_db.models.obs_analytics import Budget
from scf_db.models.pm import PMConnection, PMTaskLink
from scf_db.models.runs import WorkflowRun
from scf_worker.tasks import automations, intake, pm_dispatch

globals().update(
    {
        name: getattr(queue, name)
        for name in ("factory", "project_id", "connections", "temporal", "tracker", "enqueued")
    }
)
WS = base.WS_ID
READY = IntakeSource.TRACKER_READY
DEP = IntakeSource.DEPENDENCY_UPDATE
FLAKY = IntakeSource.FLAKY_CHECK


def configure(factory, sources=(READY,), cap=10, level="exception_only", repo="acme/widgets"):
    with factory() as session:
        workspace = session.get(Workspace, WS)
        workspace.settings = {"intake": {"sources": list(sources), "daily_cap": cap}}
        connection = session.scalar(
            select(RepositoryConnection).where(RepositoryConnection.name == repo)
        )
        autonomy.autonomy_row(session, connection).level = level
        session.commit()


@pytest.fixture
def board(factory, project_id, monkeypatch):
    monkeypatch.delenv("SCF_AUTONOMY_DISABLED", raising=False)
    connection_id = queue._connection(factory, project_id)
    configure(factory)
    return connection_id


def add(factory, board, tracker, number="1", *, status=TaskStatus.READY_FOR_AGENT, labels=()):
    tracker.add(number, labels=labels)
    with factory() as session:
        connection = session.get(PMConnection, board)
        task = Task(
            workspace_id=WS,
            project_id=connection.project_id,
            key=f"T-{number}",
            title="Old title",
            status=status,
            labels=list(labels),
        )
        session.add(task)
        session.flush()
        session.add(
            PMTaskLink(
                workspace_id=WS,
                connection_id=board,
                forge_task_id=task.id,
                provider=connection.provider,
                external_id=number,
                external_key=f"acme/widgets#{number}",
                external_url=tracker.issues[number].url,
            )
        )
        session.commit()
        return task.id


def dispatch(factory, connections, task, source=READY):
    return pm_dispatch.dispatch_run(factory, WS, task, source, connections=connections)


@pytest.mark.parametrize("level", ["supervised", "exception_only", "dark"])
def test_dispatch_action_resolves_task_and_records_decision(
    factory, project_id, board, tracker, connections, enqueued, monkeypatch, level
):
    task = add(factory, board, tracker)
    configure(factory, level=level)
    monkeypatch.setattr(automations, "_pm_connection_service", lambda: connections)
    with factory() as session:
        session.add(
            AutomationRule(
                workspace_id=WS,
                project_id=project_id,
                name="Intake",
                trigger_type="task_status_changed",
                actions=[{"type": "dispatch_run", "source": "tracker_ready"}],
            )
        )
        session.commit()
    event = AutomationTriggerEnvelope(
        trigger_type="task_status_changed",
        trigger_source="board_activity",
        trigger_event_id=uuid.uuid4(),
        workspace_id=WS,
        project_id=project_id,
        entity_id=task,
    )
    [execution] = automations.evaluate_envelope(factory, event)
    [result] = execution.action_results
    if level == "supervised":
        assert result["status"] == "forbidden"
        assert "supervised" in result["detail"]["reason"]
        assert not enqueued and not queue._entries(factory)
        with factory() as session:
            assert session.scalar(select(AuditLog)).reason == result["detail"]["reason"]
    else:
        assert result["status"] == "ok", result
        [objective] = enqueued
        assert objective.objective == "Issue 1"
        [run] = base._runs(factory)
        context = run.inputs["context"]
        assert context["automatic"] is True
        assert context["intake"]["source"] == "tracker_ready"
        assert context["intake"]["trigger"] == "ready_for_agent"
        assert dispatch(factory, connections, task).reason == "already_dispatched"
        assert intake.sweep(factory, connections) == 0


def test_source_opt_in_and_dependency_update_revalidation(
    factory, board, tracker, connections, enqueued
):
    task = add(factory, board, tracker, status=TaskStatus.READY, labels=("dependencies",))
    assert dispatch(factory, connections, task).reason == "missing_intake_evidence"
    assert dispatch(factory, connections, task, DEP).reason == "intake_source_disabled"
    assert (
        dispatch(factory, connections, task, IntakeSource.REPAIR).reason
        == "repair_source_unavailable"
    )
    configure(factory, sources=[DEP])
    tracker.add("1", labels=())
    assert dispatch(factory, connections, task, DEP).reason == "dependency_update_removed"
    tracker.add("1", labels=("dependencies",))
    assert intake.sweep(factory, connections) == 1
    [objective] = enqueued
    assert objective.context["intake"]["trigger"] == "dependencies"
    assert objective.context["intake"]["source"] == "dependency_update"


def test_flaky_follow_up_uses_recorded_gate_outcome(factory, board, tracker, connections, enqueued):
    task = add(factory, board, tracker, status=TaskStatus.READY)
    configure(factory, sources=[FLAKY])
    with factory() as session:
        run = WorkflowRun(
            workspace_id=WS,
            task_id=task,
            status=RunStatus.FAILED,
            context={
                CHECKS_KEY: [
                    {
                        "attempt": 1,
                        "checks": [
                            {"id": "unit", "source": "gate", "outcome": "flaky"},
                            {"id": "claimed", "source": "builder", "outcome": "flaky"},
                            {"id": "lint", "source": "gate", "outcome": "passed"},
                        ],
                    }
                ]
            },
        )
        session.add(run)
        session.commit()
    assert intake.sweep(factory, connections) == 1
    [objective] = enqueued
    assert "flaky" in objective.objective
    assert objective.context["intake"]["source"] == "flaky_check"
    assert objective.context["intake"]["trigger"] == f"workflow {run.id}, flaky checks unit"
    assert intake.sweep(factory, connections) == 0


@pytest.mark.parametrize("stop", ["pause", "stop", "override"])
def test_pause_and_kill_precede_budget_which_precedes_queue(
    factory, board, tracker, connections, enqueued, monkeypatch, stop
):
    assert dispatch(factory, connections, add(factory, board, tracker)).action == "dispatched"
    task = add(factory, board, tracker, "2")
    with factory() as session:
        session.add(Budget(workspace_id=WS, name="Intake", amount=Decimal("0"), hard_cap=False))
        fields = {"reason": "maintenance", "paused_by": "admin", "paused_at": datetime.now(UTC)}
        if stop == "override":
            monkeypatch.setenv("SCF_AUTONOMY_DISABLED", "1")
        else:
            pause = (
                FactoryPause(workspace_id=WS, **fields)
                if stop == "pause"
                else FactoryStop(**fields)
            )
            session.add(pause)
        session.commit()
        assert dispatch(factory, connections, task).reason == "autonomy_stopped"
        if stop == "override":
            monkeypatch.delenv("SCF_AUTONOMY_DISABLED")
        else:
            pause.resumed_at = datetime.now(UTC)
            session.commit()
    reason = dispatch(factory, connections, task).reason
    assert reason.startswith("budget_pause"), reason
    assert not queue._entries(factory)
    assert len(enqueued) == 1


def test_sweep_uses_dispatch_priority_and_rechecks_policy_on_dequeue(
    factory, board, tracker, connections, enqueued
):
    add(factory, board, tracker, labels=("priority:8",))
    add(factory, board, tracker, "2", labels=("priority:1",))
    add(factory, board, tracker, "3", labels=("priority:4",))
    assert intake.sweep(factory, connections) == 1
    assert [queue._issue_of(o) for o in enqueued] == ["2"]
    assert [e[0] for e in queue._queue(connections, board)] == ["3", "1"]
    assert queue._queue(connections, board)[0][1] == "max_active_runs_reached"
    queue._finish_runs(factory)
    assert (
        pm_dispatch.start_next_queued(factory, connection_id=board, connections=connections).action
        == "dispatched"
    )
    assert [queue._issue_of(o) for o in enqueued] == ["2", "3"]
    configure(factory, level="supervised")
    queue._finish_runs(factory)
    pm_dispatch.start_next_queued(factory, connection_id=board, connections=connections)
    assert len(enqueued) == 2
    assert "supervised" in queue._entries(factory, dropped=True)[0].reason


def test_daily_cap_is_per_repository_resets_at_utc_midnight_and_excludes_labels(
    factory, board, tracker, connections, enqueued
):
    configure(factory, cap=1)
    first = add(factory, board, tracker)
    second = add(factory, board, tracker, "2")
    assert dispatch(factory, connections, first).action == "dispatched"
    queue._finish_runs(factory)
    assert dispatch(factory, connections, second).reason == "repository_daily_cap_reached"
    with factory() as session:
        assert (
            session.scalar(select(AuditLog).where(AuditLog.target_id == second)).reason
            == "repository_daily_cap_reached"
        )
        assert intake.daily_starts(session, WS, "ACME/Widgets", datetime.now(UTC)) == 1
        assert intake.daily_starts(session, WS, "acme/web", datetime.now(UTC)) == 0
        assert intake.daily_starts(session, uuid.uuid4(), "acme/widgets", datetime.now(UTC)) == 0
        run = session.scalar(select(AgentRun))
        run.created_at = datetime.now(UTC).replace(
            hour=0, minute=0, second=0, microsecond=0
        ) - timedelta(seconds=1)
        session.commit()
    tracker.add("3")
    assert queue._label(factory, connections, board, "3")["dispatch_action"] == "dispatched"
    assert "intake" not in enqueued[-1].context
    queue._finish_runs(factory)
    assert dispatch(factory, connections, second).action == "dispatched"
    assert dispatch(factory, connections, first).reason == "already_dispatched"


def test_governed_intake_provenance_and_cap(
    factory, board, tracker, connections, temporal, enqueued
):
    configure(factory, cap=1)
    first = add(factory, board, tracker)
    second = add(factory, board, tracker, "2")
    assert dispatch(factory, connections, first).action == "dispatched"
    [run] = base._workflow_runs(factory)
    trigger = run.context["trigger"]
    assert trigger["automatic"] is True
    assert trigger["intake"]["source"] == "tracker_ready"
    assert trigger["intake"]["trigger"] == "ready_for_agent"
    assert dispatch(factory, connections, second).reason == "repository_daily_cap_reached"
    assert len(temporal.started) == 1 and not enqueued


def test_verified_label_takes_over_queued_intake_without_consuming_the_allowance(
    factory, board, tracker, connections, enqueued
):
    tracker.add("1")
    assert queue._label(factory, connections, board, "1")["dispatch_action"] == "dispatched"
    task = add(factory, board, tracker, "2")
    assert dispatch(factory, connections, task).reason == "max_active_runs_reached"
    tracker.add("2")
    assert queue._label(factory, connections, board, "2")["dispatch_action"] == "queued"
    [waiting] = queue._entries(factory)
    assert "intake" not in waiting.payload
    configure(factory, cap=0, level="supervised")
    queue._finish_runs(factory)
    assert (
        pm_dispatch.start_next_queued(factory, connection_id=board, connections=connections).action
        == "dispatched"
    )
    assert [queue._issue_of(o) for o in enqueued] == ["1", "2"]
    assert "intake" not in enqueued[-1].context


def test_new_budget_blocks_a_queued_start_and_the_next_sweep_retries(
    factory, board, tracker, connections, enqueued
):
    first = add(factory, board, tracker)
    second = add(factory, board, tracker, "2")
    assert dispatch(factory, connections, first).action == "dispatched"
    assert dispatch(factory, connections, second).action == "queued"
    queue._finish_runs(factory)
    with factory() as session:
        budget = Budget(workspace_id=WS, name="Intake", amount=Decimal("0"), hard_cap=False)
        session.add(budget)
        session.commit()
        pm_dispatch.start_next_queued(factory, connection_id=board, connections=connections)
        assert len(enqueued) == 1
        [entry] = queue._entries(factory, dropped=True)
        assert entry.reason.startswith("budget_pause")
        budget.amount = Decimal("100")
        session.commit()
    assert intake.sweep(factory, connections) == 1
    assert [queue._issue_of(o) for o in enqueued] == ["1", "2"]


def test_two_repositories_on_the_same_board_have_independent_allowances(
    factory, project_id, tracker, connections, enqueued
):
    board_id = base._seed_connection(
        factory,
        project_id,
        routes=[(10, {"labels": ["web"]}, ["acme/web"]), (1000, {}, ["acme/widgets"])],
    )
    configure(factory, cap=1)
    configure(factory, cap=1, repo="acme/web", level="dark")
    first = add(factory, board_id, tracker)
    second = add(factory, board_id, tracker, "2", labels=("web",))
    third = add(factory, board_id, tracker, "3")
    tracker.issues["2"].routing.labels = ["web"]
    assert dispatch(factory, connections, first).action == "dispatched"
    assert dispatch(factory, connections, second).action == "dispatched"
    assert [o.context["intake"]["repository"] for o in enqueued] == ["acme/widgets", "acme/web"]
    assert dispatch(factory, connections, third).reason == "repository_daily_cap_reached"
