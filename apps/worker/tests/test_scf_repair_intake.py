"""From a shipped change to policy intake and the exception inbox (#629)."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import test_policy_intake_dispatch as policy
from sqlalchemy import select

from scf_api.services.change_outcomes import record_change_event
from scf_api.services.inbox import run_items
from scf_api.services.incident_service import IncidentService
from scf_contracts.automation import IntakeSource
from scf_contracts.exception_reasons import ExceptionReason
from scf_db.models import (
    AgentRun,
    ChangeOutcome,
    ChangeVerdict,
    FactoryPause,
    Incident,
    Task,
    WorkflowRun,
)
from scf_db.models.deployment import Deployment, Environment, EnvironmentPipeline
from scf_db.models.enums import RunStatus, TaskStatus
from scf_db.models.obs_analytics import Budget
from scf_worker.tasks import intake
from scf_worker.tasks.observability import run_outcome_sweep

globals().update(
    {
        name: getattr(policy, name)
        for name in (
            "factory",
            "project_id",
            "connections",
            "temporal",
            "tracker",
            "enqueued",
            "board",
        )
    }
)
WS = policy.WS
REPAIR = IntakeSource.REPAIR
REPO = "acme/widgets"
NOW = datetime.now(UTC)


def ship(factory, board, tracker, *, restore=False, verdict=True):
    task = policy.add(factory, board, tracker, status=TaskStatus.DONE)
    tracker.close("1")
    policy.configure(factory, sources=[REPAIR])
    with factory() as s:
        project = s.get(Task, task).project_id
        run = AgentRun(workspace_id=WS, task_id=task, status=RunStatus.SUCCEEDED)
        pipeline = EnvironmentPipeline(workspace_id=WS, project_id=project, repo_id=REPO)
        s.add_all([run, pipeline])
        s.flush()
        env = Environment(
            workspace_id=WS,
            pipeline_id=pipeline.id,
            name="prod",
            rank=0,
            provider_config={"provider": "github_deployments" if restore else "github_actions"},
        )
        change = ChangeOutcome(
            workspace_id=WS,
            agent_run_id=run.id,
            repo_full_name=REPO,
            pr_number=41,
            outcome="landed",
            outcome_at=NOW,
            merge_commit_sha="b" * 40,
        )
        s.add_all([env, change])
        s.flush()
        deploy = Deployment(
            workspace_id=WS,
            project_id=project,
            pipeline_id=pipeline.id,
            environment_id=env.id,
            environment_name="prod",
            repo_id=REPO,
            commit_sha=change.merge_commit_sha,
            initiated_by="agent",
            state="succeeded",
            finished_at=NOW,
        )
        s.add(deploy)
        if verdict:
            s.add(
                ChangeVerdict(
                    workspace_id=WS,
                    change_outcome_id=change.id,
                    verdict="failed",
                    evidence=[{"signal": "rolled_back"}],
                    decided_at=NOW,
                )
            )
        s.commit()
    run_outcome_sweep(factory)
    return task, change.id, deploy.id


def link(session, deployment_id, key):
    deployment = session.get(Deployment, deployment_id)
    incident = Incident(
        workspace_id=WS,
        project_id=deployment.project_id,
        key=key,
        title="Checkout errors",
    )
    session.add(incident)
    session.flush()
    IncidentService(session, WS, board=None).link_deployment(incident.id, deployment_id)
    return incident.id


def test_repair_evidence_is_additive_across_redelivery_and_sources(factory, board, tracker):
    _, change, deploy = ship(factory, board, tracker)
    with factory() as s:
        first = link(s, deploy, "I1")
        second = link(s, deploy, "I2")
        verdict = s.scalar(select(ChangeVerdict))
        verdict.evidence = [{"signal": "reverted"}]
        s.commit()
    run_outcome_sweep(factory)
    run_outcome_sweep(factory)
    with factory() as s:
        evidence = s.get(ChangeOutcome, change).repair_item["evidence"]
        assert len(evidence) == 4
        assert {e["incident_id"] for e in evidence if "incident_id" in e} == {
            str(first),
            str(second),
        }
        assert [e["failure"] for e in evidence if e.get("verdict_id") == str(verdict.id)] == [
            [{"signal": "rolled_back"}],
            [{"signal": "reverted"}],
        ]


def test_incident_revert_lands_before_the_one_forward_fix(
    factory, board, tracker, connections, enqueued
):
    task, change, deploy = ship(factory, board, tracker, restore=True, verdict=False)
    with factory() as s:
        assert s.get(ChangeOutcome, change).repair_item is None
        link(s, deploy, "I1")
    assert intake.sweep(factory, connections) == 1
    [revert] = enqueued
    assert revert.objective == "Revert acme/widgets#41"
    assert "Checkout errors" in revert.description and "b" * 40 in revert.description
    policy.queue._finish_runs(factory)
    assert intake.sweep(factory, connections) == 0
    with factory() as s:
        run = s.get(AgentRun, uuid.UUID(revert.context["agent_run_id"]))
        record_change_event(
            s,
            run=run,
            event_type="pull_request",
            repo_full_name=REPO,
            number=42,
            payload={
                "action": "closed",
                "pull_request": {"merged": True, "body": "Reverts acme/widgets#41"},
            },
        )
        assert s.get(ChangeOutcome, change).reverted_by_pr_number == 42
        assert (
            s.scalar(select(ChangeOutcome).where(ChangeOutcome.pr_number == 42)).original_change_id
            == change
        )
    assert intake.sweep(factory, connections) == 1
    fix = enqueued[-1]
    assert fix.context["intake"]["repair"]["phase"] == "forward"
    assert fix.context["intake"]["id"] != revert.context["intake"]["id"]
    with factory() as s:
        run = s.get(AgentRun, uuid.UUID(fix.context["agent_run_id"]))
        run.status = RunStatus.FAILED
        run.output = {"error": "checks_failed"}
        s.commit()
    assert intake.sweep(factory, connections) == 0
    with factory() as s:
        link(s, deploy, "I2")
        [exception] = run_items(s, WS)
        assert exception.exception == ExceptionReason.REPAIR_LIMIT
        assert s.get(ChangeOutcome, change).repair_item["phase"] == "repair_limit"
    assert policy.dispatch(factory, connections, task, REPAIR).action == "skipped"
    assert len(enqueued) == 2


def test_forward_fix_obeys_policy_and_rechecks_queue(
    factory, board, tracker, connections, enqueued
):
    task, _, _ = ship(factory, board, tracker)

    def attempt():
        return policy.dispatch(factory, connections, task, REPAIR)

    policy.configure(factory, sources=[REPAIR], level="supervised")
    assert "supervised" in attempt().reason
    policy.configure(factory, sources=[REPAIR], cap=0)
    assert attempt().reason == "repository_daily_cap_reached"
    policy.configure(factory, sources=[REPAIR, policy.READY])
    other = policy.add(factory, board, tracker, "2")
    assert policy.dispatch(factory, connections, other).action == "dispatched"
    assert attempt().reason == "max_active_runs_reached"
    policy.queue._finish_runs(factory)
    with factory() as s:
        pause = FactoryPause(
            workspace_id=WS, reason="maintenance", paused_by="admin", paused_at=NOW
        )
        budget = Budget(workspace_id=WS, name="Intake", amount=Decimal("0"), hard_cap=False)
        s.add_all([pause, budget])
        s.commit()
        assert intake.sweep(factory, connections) == 0
        assert attempt().reason == "autonomy_stopped"
        pause.resumed_at = NOW
        s.commit()
        assert attempt().reason.startswith("budget_pause")
        budget.amount = Decimal("100")
        s.commit()
    assert intake.sweep(factory, connections) == 1
    assert enqueued[-1].context["intake"]["source"] == "repair"


def test_failed_governed_fix_reaches_the_inbox_once(factory, board, tracker, connections, temporal):
    _, change, _ = ship(factory, board, tracker)
    assert intake.sweep(factory, connections) == 1
    with factory() as s:
        run = s.scalar(select(WorkflowRun))
        trigger = run.context["trigger"]
        assert trigger["intake"]["repair"]["original_change_id"] == str(change)
        assert trigger["intake"]["repair"]["phase"] == "forward"
        assert "rolled_back" in trigger["objective"]["description"]
        run.status = RunStatus.FAILED
        s.commit()
    for _ in range(2):
        assert intake.sweep(factory, connections) == 0
    with factory() as s:
        [exception] = run_items(s, WS)
        assert exception.reason == "repair_limit"
        assert exception.exception == ExceptionReason.REPAIR_LIMIT
    assert len(temporal.started) == 1


def test_failed_shipped_fix_escalates_original_without_recursive_repair(
    factory, board, tracker, connections, enqueued
):
    _, change, _ = ship(factory, board, tracker)
    assert intake.sweep(factory, connections) == 1
    [fix] = enqueued
    policy.queue._finish_runs(factory)
    with factory() as s:
        agent = s.get(AgentRun, uuid.UUID(fix.context["agent_run_id"]))
        record_change_event(
            s,
            run=agent,
            event_type="pull_request",
            repo_full_name=REPO,
            number=43,
            payload={"action": "closed", "pull_request": {"merged": True}},
        )
    assert intake.sweep(factory, connections) == 0
    with factory() as s:
        child = s.scalar(select(ChangeOutcome).where(ChangeOutcome.pr_number == 43))
        assert s.get(ChangeOutcome, change).repair_item["fixed_by"] == str(child.id)
        s.add(
            ChangeVerdict(
                workspace_id=WS,
                change_outcome_id=child.id,
                verdict="failed",
                evidence=[{"signal": "rolled_back"}],
                decided_at=NOW,
            )
        )
        s.commit()
    run_outcome_sweep(factory)
    assert intake.sweep(factory, connections) == 0
    with factory() as s:
        assert s.get(ChangeOutcome, child.id).repair_item is None
        assert s.get(ChangeOutcome, change).repair_item["phase"] == "repair_limit"
        assert s.get(AgentRun, agent.id).output["error"] == "repair_limit"


def test_incident_requires_matching_repository_even_for_same_commit(factory, board, tracker):
    _, change, deploy = ship(factory, board, tracker, verdict=False)
    with factory() as s:
        deployment = s.get(Deployment, deploy)
        deployment.repo_id = "another/repo"
        s.commit()
        link(s, deploy, "I1")
        assert s.get(ChangeOutcome, change).repair_item is None
