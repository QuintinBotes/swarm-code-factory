"""A repair PR goes through ordinary PR delivery, provenance and risk checks."""

from datetime import UTC, datetime

import pytest
import test_auto_integration_eligibility as integration
import test_temporal_open_pr as delivery
from sqlalchemy import select
from temporalio.testing import ActivityEnvironment

from scf_api.services.automation_actions import AUTO_INTEGRATION_SUBJECT
from scf_api.services.change_outcomes import record_change_event
from scf_api.services.repairs import RepairProposal
from scf_contracts import RiskClass, RiskEvaluation
from scf_contracts.attestation import decode_statement
from scf_db.models import (
    AgentRun,
    ApprovalRequest,
    ChangeOutcome,
    IntegrationQueueEntry,
    User,
    WorkflowRun,
)
from scf_db.models.enums import ApprovalGate, ApprovalStatus
from scf_db.risk_repository import RiskRepository
from scf_worker.tasks.integration_queue import AutoIntegrationDispatcher, ScfIntegrationQueue

globals().update({name: getattr(delivery, name) for name in ("factory", "remotes", "pem")})
WS = delivery.WS
REPO = delivery.REPO


@pytest.mark.parametrize("phase", ["revert", "forward"])
async def test_repair_pr_links_signed_original_and_obeys_integration_policy(
    factory, remotes, pem, phase
):
    workflow_id = delivery._seed(factory)
    with factory() as s:
        workflow = s.get(WorkflowRun, workflow_id)
        task = workflow.task_id
        original = AgentRun(workspace_id=WS, task_id=task)
        s.add(original)
        s.flush()
        change = ChangeOutcome(
            workspace_id=WS,
            agent_run_id=original.id,
            repo_full_name=REPO,
            pr_number=41,
            outcome="landed",
            outcome_at=datetime.now(UTC),
            merge_commit_sha="b" * 40,
        )
        s.add(change)
        s.flush()
        proposal = RepairProposal(
            original_change_id=change.id,
            repository=REPO,
            pr_number=41,
            merge_commit_sha=change.merge_commit_sha,
            phase=phase,
        )
        workflow.context = {
            "trigger": {
                "intake": {
                    "id": proposal.delivery_id,
                    "source": "repair",
                    "repair": proposal.model_dump(mode="json"),
                }
            },
            "reviews": [{"attempt": 1, "verdict": "approve"}],
        }
        s.commit()
    github = delivery.FakeGitHub()
    activities = delivery._activities(factory, remotes, pem, github)
    await ActivityEnvironment().run(
        activities.open_pr_with_spec_traceability, delivery._input(workflow_id)
    )
    [pr] = github.created
    expected = "Reverts" if phase == "revert" else "Repairs"
    assert pr["body"].startswith(f"{expected} acme/app#41\n")
    [signed] = delivery._attestations(factory, workflow_id)
    statement = decode_statement(signed.envelope["payload"])
    assert statement.predicate["original_change_id"] == str(change.id)

    queue = ScfIntegrationQueue(factory, kick=lambda *_: None)
    host = integration.FakeHost({1: integration._pr(head=delivery.HEAD)}, integration.GREEN)
    dispatcher = AutoIntegrationDispatcher(
        factory, policy=integration.ENFORCING, host=host, queues=lambda repo: queue
    )
    ctx = integration._ctx(task)
    ctx.envelope.workspace_id = WS
    check = dispatcher.check(ref=str(task), ctx=ctx)
    assert "classification_for_head" in check.missing
    assert check.authorisation_id is None
    with factory() as s:
        RiskRepository(s).record_classification(
            WS,
            RiskEvaluation(derived_class=RiskClass.LOW, final_class=RiskClass.LOW),
            commit_sha=delivery.HEAD,
            signals={},
            enforcement_mode="enforcing",
            workflow_run_id=workflow_id,
        )
        s.commit()
    check = dispatcher.check(ref=str(task), ctx=ctx)
    assert not check.missing
    assert check.authorisation_id is None
    with factory() as s:
        user = User(workspace_id=WS, email="owner@acme.test", name="Owner")
        s.add(user)
        s.flush()
        approval = ApprovalRequest(
            workspace_id=WS,
            subject_type=AUTO_INTEGRATION_SUBJECT,
            gate=ApprovalGate.AUTOMATION_ACTION,
            status=ApprovalStatus.APPROVED,
            payload={"repository": REPO},
            decided_by_id=user.id,
            decided_at=datetime.now(UTC),
        )
        s.add(approval)
        s.commit()
    check = dispatcher.check(ref=str(task), ctx=ctx)
    assert not check.missing and check.authorisation_id == approval.id
    dispatcher.merge(check=check, method="squash", ctx=ctx)
    with factory() as s:
        [entry] = s.scalars(select(IntegrationQueueEntry)).all()
        assert entry.pr_number == 1 and entry.authorisation_id == approval.id
        agent = s.scalar(select(AgentRun).where(AgentRun.workflow_run_id == workflow_id))
        record_change_event(
            s,
            run=agent,
            event_type="pull_request",
            repo_full_name=REPO,
            number=1,
            payload={"action": "closed", "pull_request": {"merged": True, "body": pr["body"]}},
        )
        repair = s.scalar(select(ChangeOutcome).where(ChangeOutcome.agent_run_id == agent.id))
        assert repair.original_change_id == change.id
        assert (s.get(ChangeOutcome, change.id).reverted_at is not None) == (phase == "revert")
