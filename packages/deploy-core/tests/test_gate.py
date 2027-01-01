"""Deployment gate evaluator — AC5, AC6, AC7, AC14, AC24."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from conftest import (
    WS_ID,
    FakeGitHub,
    FakePolicyReader,
    FakeValidationReader,
    make_deployment,
    seed_pipeline,
)
from sqlalchemy.orm import Session

from scf_contracts.dtos import DeployRules
from scf_db.models import FactoryPause, RepositoryConnection
from scf_deploy.freeze import FakeClock
from scf_deploy.gate import DeploymentGateEvaluator
from scf_deploy.repository import DeploymentRepository
from scf_deploy.states import (
    DeploymentState,
    DeploymentTrigger,
    GateCheckName,
    GateCheckStatus,
)

WED_NOON = FakeClock(datetime(2026, 6, 24, 12, 0, tzinfo=UTC))


def _evaluator(session: Session, **kw) -> DeploymentGateEvaluator:
    repo = DeploymentRepository(session, workspace_id=WS_ID)
    return DeploymentGateEvaluator(
        repo,
        policy=kw.get("policy", FakePolicyReader()),
        ci=kw.get("ci", FakeGitHub()),
        validation=kw.get("validation", FakeValidationReader()),
        security=kw.get("security"),
        clock=kw.get("clock", WED_NOON),
    )


def _check(ev, name: GateCheckName) -> GateCheckStatus:
    return next(c.status for c in ev.checks if c.name == name)


def test_rank0_skips_predecessor_and_clears(session: Session, project_id) -> None:
    seeded = seed_pipeline(session, project_id=project_id)
    dep = make_deployment(session, seeded["env"]["dev"], "abc123")
    ev = _evaluator(session).evaluate(dep.id)
    assert _check(ev, GateCheckName.PREDECESSOR_SUCCEEDED) == GateCheckStatus.SKIPPED
    assert ev.can_proceed is True
    assert ev.requires_human_approval is False  # dev unrestricted, no approval


def test_predecessor_failed_blocks(session: Session, project_id) -> None:
    seeded = seed_pipeline(session, project_id=project_id)
    # staging on abc123, request production for def456 -> predecessor mismatch
    make_deployment(session, seeded["env"]["staging"], "abc123", state=DeploymentState.SUCCEEDED)
    dep = make_deployment(session, seeded["env"]["production"], "def456")
    ev = _evaluator(session).evaluate(dep.id)
    assert _check(ev, GateCheckName.PREDECESSOR_SUCCEEDED) == GateCheckStatus.FAILED
    assert ev.can_proceed is False
    assert any("def456" in r for r in ev.blocking_reasons)


def test_predecessor_passes_same_commit(session: Session, project_id) -> None:
    seeded = seed_pipeline(session, project_id=project_id)
    make_deployment(session, seeded["env"]["staging"], "abc123", state=DeploymentState.SUCCEEDED)
    dep = make_deployment(session, seeded["env"]["production"], "abc123")
    ev = _evaluator(session).evaluate(dep.id)
    assert _check(ev, GateCheckName.PREDECESSOR_SUCCEEDED) == GateCheckStatus.PASSED


def test_ci_red_blocks(session: Session, project_id) -> None:
    seeded = seed_pipeline(session, project_id=project_id)
    dep = make_deployment(session, seeded["env"]["dev"], "abc123")
    ev = _evaluator(session, ci=FakeGitHub(status="failure")).evaluate(dep.id)
    assert _check(ev, GateCheckName.CI_GREEN) == GateCheckStatus.FAILED
    assert ev.can_proceed is False


def test_ci_pending_blocks(session: Session, project_id) -> None:
    seeded = seed_pipeline(session, project_id=project_id)
    dep = make_deployment(session, seeded["env"]["dev"], "abc123")
    ev = _evaluator(session, ci=FakeGitHub(status="pending")).evaluate(dep.id)
    assert _check(ev, GateCheckName.CI_GREEN) == GateCheckStatus.FAILED


def test_spec_validated_needs_a_passing_record(session: Session, project_id) -> None:
    seeded = seed_pipeline(
        session,
        project_id=project_id,
        gate_overrides={"staging": {"required_checks": ["ci_green", "spec_validated"]}},
    )
    make_deployment(session, seeded["env"]["dev"], "abc123", state=DeploymentState.SUCCEEDED)
    dep = make_deployment(session, seeded["env"]["staging"], "abc123")
    # No record, or no reader -> blocks
    for validation in (FakeValidationReader(), None):
        ev = _evaluator(session, validation=validation).evaluate(dep.id)
        assert _check(ev, GateCheckName.SPEC_VALIDATED) == GateCheckStatus.FAILED
        assert ev.can_proceed is False
    # validation pass
    ev2 = _evaluator(session, validation=FakeValidationReader("pass")).evaluate(dep.id)
    assert _check(ev2, GateCheckName.SPEC_VALIDATED) == GateCheckStatus.PASSED
    # validation fail -> blocks
    ev3 = _evaluator(session, validation=FakeValidationReader("fail")).evaluate(dep.id)
    assert _check(ev3, GateCheckName.SPEC_VALIDATED) == GateCheckStatus.FAILED


class _Broken:
    """A reader whose source cannot be reached."""

    def _fail(self, *args: object) -> None:
        raise OSError("no route")

    deploy_rules = get_combined_status = validation_status = critical_findings = _fail


class _Findings:
    def __init__(self, count: int | None) -> None:
        self.count = count

    def critical_findings(self, repo_id: str, commit_sha: str) -> int | None:
        return self.count


@pytest.mark.parametrize(
    ("security", "status"),
    [
        (None, GateCheckStatus.FAILED),
        (_Broken(), GateCheckStatus.FAILED),
        (_Findings(None), GateCheckStatus.FAILED),
        (_Findings(2), GateCheckStatus.FAILED),
        (_Findings(0), GateCheckStatus.PASSED),
    ],
)
def test_security_clean_needs_a_count_of_none(
    session: Session, project_id, security, status: GateCheckStatus
) -> None:
    seeded = seed_pipeline(
        session,
        project_id=project_id,
        gate_overrides={"dev": {"required_checks": ["security_clean"]}},
    )
    dep = make_deployment(session, seeded["env"]["dev"], "abc123")
    ev = _evaluator(session, security=security).evaluate(dep.id)
    assert _check(ev, GateCheckName.SECURITY_CLEAN) == status
    assert ev.can_proceed is (status == GateCheckStatus.PASSED)


@pytest.mark.parametrize("reader", ["policy", "ci", "validation"])
@pytest.mark.parametrize("given", [None, _Broken()])
def test_what_cannot_be_read_blocks_with_a_reason(
    session: Session, project_id, reader: str, given
) -> None:
    required = {"required_checks": ["ci_green", "spec_validated"]}
    seeded = seed_pipeline(session, project_id=project_id, gate_overrides={"dev": required})
    dep = make_deployment(session, seeded["env"]["dev"], "abc123")
    readers = {"validation": FakeValidationReader("pass"), reader: given}
    ev = _evaluator(session, **readers).evaluate(dep.id)
    assert ev.can_proceed is False
    assert len(ev.blocking_reasons) == 1 and ev.blocking_reasons[0]


@pytest.mark.parametrize("environment", ["dev", "production"])
@pytest.mark.parametrize(
    ("merged", "why"), [(False, "merge it first"), (RuntimeError("host down"), "host down")]
)
def test_a_commit_that_is_not_known_to_be_merged_is_refused(
    session: Session, project_id, environment: str, merged: bool | Exception, why: str
) -> None:
    seeded = seed_pipeline(session, project_id=project_id)
    dep = make_deployment(session, seeded["env"][environment], "abc123")
    policy = FakePolicyReader(DeployRules())
    policy.merged = merged
    ev = _evaluator(session, policy=policy).evaluate(dep.id)
    assert ev.can_proceed is False
    assert _check(ev, GateCheckName.POLICY_ALLOWS) == GateCheckStatus.FAILED
    assert why in ev.blocking_reasons[0]


@pytest.mark.parametrize("environment", ["dev", " Dev "])
def test_an_environment_the_policy_restricts_needs_approval_whatever_the_pipeline_says(
    session: Session, project_id, environment: str
) -> None:
    seeded = seed_pipeline(session, project_id=project_id)
    dep = make_deployment(session, seeded["env"]["dev"], "abc123")
    rules = DeployRules(allow_agent_deploy=True, restricted_environments=[environment])
    ev = _evaluator(session, policy=FakePolicyReader(rules)).evaluate(dep.id)
    assert (ev.can_proceed, ev.requires_human_approval) == (True, True)


@pytest.mark.parametrize("env_requires_approval", [True, False])
@pytest.mark.parametrize("trigger", [DeploymentTrigger.MANUAL, DeploymentTrigger.AGENT])
def test_restricted_always_requires_approval(
    session: Session, project_id, env_requires_approval: bool, trigger
) -> None:
    seeded = seed_pipeline(session, project_id=project_id)
    staging = seeded["env"]["staging"]
    # Even if someone forces requires_approval False, restricted forces it True.
    staging.requires_approval = env_requires_approval
    session.flush()
    make_deployment(session, seeded["env"]["dev"], "abc123", state=DeploymentState.SUCCEEDED)
    dep = make_deployment(session, staging, "abc123", trigger=trigger)
    ev = _evaluator(session).evaluate(dep.id)
    assert ev.requires_human_approval is True


def test_agent_without_allow_requires_approval(session: Session, project_id) -> None:
    seeded = seed_pipeline(session, project_id=project_id)
    # dev is unrestricted; agent deploy with allow_agent_deploy False still gates.
    dep = make_deployment(session, seeded["env"]["dev"], "abc123", trigger=DeploymentTrigger.AGENT)
    ev = _evaluator(session).evaluate(dep.id)
    assert ev.requires_human_approval is True
    # policy still permits (human can approve), so can_proceed is not blocked by it
    assert _check(ev, GateCheckName.POLICY_ALLOWS) == GateCheckStatus.PASSED


def test_not_frozen_blocks_then_override_clears(session: Session, project_id) -> None:
    freeze = {
        "freeze_windows": [
            {"start_day": 4, "start_time": "17:00", "end_day": 0, "end_time": "09:00"}
        ]
    }
    seeded = seed_pipeline(session, project_id=project_id, gate_overrides={"production": freeze})
    make_deployment(session, seeded["env"]["staging"], "abc123", state=DeploymentState.SUCCEEDED)
    dep = make_deployment(session, seeded["env"]["production"], "abc123")
    sat = FakeClock(datetime(2026, 6, 27, 12, 0, tzinfo=UTC))  # Saturday -> frozen
    ev = _evaluator(session, clock=sat).evaluate(dep.id)
    assert _check(ev, GateCheckName.NOT_FROZEN) == GateCheckStatus.FAILED
    assert ev.can_proceed is False
    # Override the freeze and re-evaluate.
    dep.freeze_override_by = uuid.uuid4()
    session.flush()
    ev2 = _evaluator(session, clock=sat).evaluate(dep.id)
    assert _check(ev2, GateCheckName.NOT_FROZEN) == GateCheckStatus.PASSED


def test_unknown_env_to_policy_fails_policy_check(session: Session, project_id) -> None:
    # Policy that does not list 'dev' at all.
    rules = DeployRules(allow_agent_deploy=True, environments=["prod-only"])
    seeded = seed_pipeline(session, project_id=project_id, restricted=())
    dep = make_deployment(session, seeded["env"]["dev"], "abc123")
    ev = _evaluator(session, policy=FakePolicyReader(rules)).evaluate(dep.id)
    assert _check(ev, GateCheckName.POLICY_ALLOWS) == GateCheckStatus.FAILED
    assert ev.can_proceed is False


def test_persist_writes_check_rows(session: Session, project_id) -> None:
    seeded = seed_pipeline(session, project_id=project_id)
    dep = make_deployment(session, seeded["env"]["dev"], "abc123")
    repo = DeploymentRepository(session, workspace_id=WS_ID)
    _evaluator(session).evaluate(dep.id, persist=True)
    rows = repo.checks(dep.id)
    assert {r.name for r in rows} >= {
        GateCheckName.POLICY_ALLOWS,
        GateCheckName.PREDECESSOR_SUCCEEDED,
        GateCheckName.CI_GREEN,
        GateCheckName.NOT_FROZEN,
    }


def test_a_disabled_pipeline_passes_no_gate(session: Session, project_id) -> None:
    seeded = seed_pipeline(session, project_id=project_id)
    dep = make_deployment(session, seeded["env"]["dev"], "abc123")
    assert _evaluator(session).evaluate(dep.id).can_proceed is True
    seeded["pipeline"].enabled = False

    ev = _evaluator(session).evaluate(dep.id)

    assert (ev.can_proceed, ev.blocking_reasons) == (False, ["the pipeline is disabled"])


def test_evaluate_is_total(session: Session, project_id) -> None:
    """Restricted-env cases always require approval; evaluation never raises."""
    seeded = seed_pipeline(session, project_id=project_id)
    for env_name in ("dev", "staging", "production"):
        for ci_status in ("success", "failure", None):
            for trig in (DeploymentTrigger.MANUAL, DeploymentTrigger.AGENT):
                dep = make_deployment(session, seeded["env"][env_name], "abc123", trigger=trig)
                ev = _evaluator(session, ci=FakeGitHub(status=ci_status)).evaluate(dep.id)
                assert ev.environment == env_name
                if seeded["env"][env_name].is_restricted:
                    assert ev.requires_human_approval is True
                # Free the environment's active slot for the next iteration.
                session.delete(dep)
                session.flush()


@pytest.mark.parametrize(
    ("trigger", "waits"),
    [
        (DeploymentTrigger.AUTO_PROMOTE, True),
        (DeploymentTrigger.AUTOMATION, True),
        (DeploymentTrigger.MANUAL, False),
    ],
)
@pytest.mark.parametrize("stopped_by", ["pause", "environment"])
def test_a_stopped_factory_holds_what_no_person_asked_for(
    session: Session,
    project_id,
    monkeypatch: pytest.MonkeyPatch,
    trigger: DeploymentTrigger,
    waits: bool,
    stopped_by: str,
) -> None:
    """#610: a deploy released by policy waits for a person; a person's own does not."""
    seeded = seed_pipeline(session, project_id=project_id)
    dep = make_deployment(session, seeded["env"]["dev"], "abc123", trigger=trigger)
    assert _evaluator(session).evaluate(dep.id).requires_human_approval is False
    if stopped_by == "pause":
        session.add(
            FactoryPause(
                workspace_id=WS_ID,
                reason="r",
                paused_by="user:a",
                paused_at=datetime(2026, 6, 24, tzinfo=UTC),
                cancel_in_flight=False,
            )
        )
        session.flush()
    else:
        monkeypatch.setenv("SCF_AUTONOMY_DISABLED", "1")

    assert _evaluator(session).evaluate(dep.id).requires_human_approval is waits


@pytest.mark.parametrize("repo_id", ["github.com/org/api", "https://github.com/org/api.git"])
def test_repository_pause_holds_an_automated_deployment_by_url(
    session: Session, project_id: uuid.UUID, repo_id: str
) -> None:
    seeded = seed_pipeline(session, project_id=project_id)
    seeded["pipeline"].repo_id = repo_id
    dep = make_deployment(
        session, seeded["env"]["dev"], "abc123", trigger=DeploymentTrigger.AUTOMATION
    )
    dep.repo_id = seeded["pipeline"].repo_id
    connection = RepositoryConnection(workspace_id=WS_ID, repo_id="1", name="org/api")
    session.add(connection)
    session.flush()
    assert not _evaluator(session).evaluate(dep.id).requires_human_approval

    session.add(
        FactoryPause(
            workspace_id=WS_ID,
            repository_connection_id=connection.id,
            reason="maintenance",
            paused_by="user:a",
            paused_at=datetime(2026, 6, 24, tzinfo=UTC),
        )
    )
    session.flush()
    assert _evaluator(session).evaluate(dep.id).requires_human_approval
