"""A real provider takes time and can be missing: refusals, polling and rollbacks (#612)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from conftest import (
    WS_ID,
    FakeGitHub,
    FakePolicyReader,
    FakeValidationReader,
    make_approved,
    make_deployment,
    seed_pipeline,
)
from sqlalchemy.orm import Session

from scf_contracts.dtos import DeployRules
from scf_contracts.testing import RecordingRiskReader
from scf_db.models.deployment import Deployment, Environment
from scf_deploy.errors import (
    HealthCheckDeferredError,
    HealthCheckNotConfiguredError,
    ProviderError,
    ProviderNotConfiguredError,
)
from scf_deploy.freeze import SystemClock
from scf_deploy.health import ScriptedHealthChecker
from scf_deploy.orchestrator import DeploymentOrchestrator
from scf_deploy.providers import NullDeployProvider
from scf_deploy.schemas import DeployStatus, HealthCheckResult, HealthCheckSpec
from scf_deploy.states import (
    DeploymentEvent,
    DeploymentEventType,
    DeploymentKind,
    DeploymentState,
)

PENDING = DeployStatus(state="in_progress", finished=False)
SUCCESS = DeployStatus(state="success", finished=True)


class Deferred:
    def check(self, spec: HealthCheckSpec, *, deployment_id: uuid.UUID) -> HealthCheckResult:
        raise HealthCheckDeferredError("the worker runs it")


def refuse(error: Exception) -> Any:
    def resolve(config: dict[str, Any]) -> Any:
        raise error

    return resolve


def orchestrator(session: Session, **kw: Any) -> DeploymentOrchestrator:
    provider = kw.pop("provider", None) or NullDeployProvider()
    health = kw.pop("health", None) or ScriptedHealthChecker([True])
    return DeploymentOrchestrator(
        session,
        workspace_id=WS_ID,
        **{
            "provider_resolver": lambda config: provider,
            "health_resolver": lambda config: health,
            "policy": FakePolicyReader(),
            "ci": FakeGitHub(),
            "validation": FakeValidationReader(),
            "clock": SystemClock(),
            **kw,
        },
    )


@pytest.fixture
def env(session: Session, project_id: uuid.UUID) -> Environment:
    """``production``, which rolls back, with ``old111`` live."""
    production: Environment = seed_pipeline(session, project_id=project_id)["env"]["production"]
    make_deployment(
        session,
        production,
        "old111",
        state=DeploymentState.SUCCEEDED,
        finished_at=datetime(2026, 6, 20, tzinfo=UTC),
    )
    return production


def approved(session: Session, env: Environment) -> Deployment:
    return make_approved(session, env, "new222")


# ------------------------------------------------------------------- refusals
@pytest.mark.parametrize("deploy_mode", ["auto", "gated"])
@pytest.mark.parametrize(
    ("resolver", "error"),
    [
        ("provider_resolver", ProviderNotConfiguredError("none")),
        ("health_resolver", HealthCheckNotConfiguredError("none")),
    ],
)
def test_the_gate_refuses_a_deployment_without_a_provider_or_a_health_check(
    session: Session, project_id: uuid.UUID, resolver: str, error: Exception, deploy_mode: str
) -> None:
    dev = seed_pipeline(session, project_id=project_id)["env"]["dev"]
    dev.health_check = {"kind": "http", "url": "http://app.test/health"}
    dep = make_deployment(session, dev, "new222")
    orch = orchestrator(
        session,
        risk=RecordingRiskReader("enforcing", deploy_mode=deploy_mode),
        **{resolver: refuse(error)},
    )

    assert orch.advance(dep.id) is DeploymentState.GATE_REJECTED

    assert str(error) in (dep.failure_reason or "")


def test_a_provider_that_goes_before_the_approval_rejects_the_deployment(
    session: Session, env: Environment
) -> None:
    dep = approved(session, env)
    orch = orchestrator(session, provider_resolver=refuse(ProviderNotConfiguredError("gone")))

    assert orch.advance(dep.id) is DeploymentState.GATE_REJECTED

    assert dep.failure_reason == "deploy_provider_not_configured: gone"


def test_a_provider_that_refuses_the_deploy_fails_it(session: Session, env: Environment) -> None:
    class Refusing(NullDeployProvider):
        def trigger(self, req: Any) -> Any:
            raise ProviderError("webhook deploy failed: 503")

    dep = approved(session, env)

    assert orchestrator(session, provider=Refusing()).advance(dep.id) is DeploymentState.FAILED

    assert dep.failure_reason == "webhook deploy failed: 503"


# ------------------------------------------------------------ after the approval
@pytest.mark.parametrize(
    ("readers", "reason"),
    [
        ({"ci": FakeGitHub(status="failure")}, "CI combined status is failure"),
        ({"policy": None}, "policy"),
        ({"policy": FakePolicyReader(DeployRules(environments=["dev"]))}, "not declared"),
    ],
)
def test_an_approved_deployment_goes_out_only_while_its_gate_passes(
    session: Session, env: Environment, readers: dict[str, Any], reason: str
) -> None:
    dep = approved(session, env)
    provider = NullDeployProvider()

    state = orchestrator(session, provider=provider, **readers).advance(dep.id)

    assert (state, provider.triggered) == (DeploymentState.GATE_REJECTED, [])
    assert reason in (dep.failure_reason or "")


def test_a_deployment_that_needed_no_approval_waits_for_none_it_now_needs(
    session: Session, project_id: uuid.UUID
) -> None:
    dev = seed_pipeline(session, project_id=project_id)["env"]["dev"]
    dep = make_deployment(session, dev, "new222", state=DeploymentState.APPROVED)
    provider = NullDeployProvider()
    restricting = FakePolicyReader(DeployRules(restricted_environments=["dev"]))

    state = orchestrator(session, provider=provider, policy=restricting).advance(dep.id)

    assert (state, provider.triggered) == (DeploymentState.GATE_REJECTED, [])
    assert "a person's approval" in (dep.failure_reason or "")


# -------------------------------------------------------------------- polling
def test_a_deploy_in_progress_waits_and_the_next_advance_finishes_it(
    session: Session, env: Environment
) -> None:
    dep = approved(session, env)
    orch = orchestrator(session, provider=NullDeployProvider([PENDING, PENDING, SUCCESS]))

    states = [orch.advance(dep.id) for _ in range(3)]

    assert states == [
        DeploymentState.DEPLOYING,
        DeploymentState.DEPLOYING,
        DeploymentState.SUCCEEDED,
    ]


class Unreachable(NullDeployProvider):
    def get_status(self, handle: Any) -> DeployStatus:
        raise OSError("no route")


@pytest.mark.parametrize("provider", [Unreachable(), NullDeployProvider([PENDING])])
def test_a_deploy_with_no_result_waits_until_its_timeout_and_then_fails(
    session: Session, env: Environment, provider: NullDeployProvider
) -> None:
    dep = approved(session, env)
    orch = orchestrator(session, provider=provider)
    assert orch.advance(dep.id) is DeploymentState.DEPLOYING

    dep.started_at = datetime.now(UTC) - timedelta(seconds=1801)

    assert orch.advance(dep.id) is DeploymentState.FAILED
    assert (dep.failure_reason or "").startswith("no result within 1800s")


def test_a_check_this_process_may_not_run_is_left_for_the_one_that_may(
    session: Session, env: Environment
) -> None:
    dep = approved(session, env)

    assert orchestrator(session, health=Deferred()).advance(dep.id) is DeploymentState.VERIFYING

    assert (dep.health_status, dep.failure_reason) == (None, None)
    assert orchestrator(session).advance(dep.id) is DeploymentState.SUCCEEDED


# ------------------------------------------------------------------- rollback
def test_a_rollback_waits_for_its_own_deployment_and_is_made_once(
    session: Session, env: Environment
) -> None:
    dep = approved(session, env)
    # new222 deploys at once and fails its check; old111 takes two polls to come back.
    orch = orchestrator(
        session,
        provider=NullDeployProvider([SUCCESS, PENDING, PENDING, SUCCESS]),
        health=ScriptedHealthChecker([False, True]),
    )

    states = [orch.advance(dep.id) for _ in range(3)]

    assert states == [
        DeploymentState.ROLLING_BACK,
        DeploymentState.ROLLING_BACK,
        DeploymentState.ROLLED_BACK,
    ]
    rollbacks = [
        d
        for d in orch.repo.list_deployments(project_id=dep.project_id)
        if d.kind == DeploymentKind.ROLLBACK
    ]
    assert [(d.commit_sha, d.state) for d in rollbacks] == [("old111", DeploymentState.SUCCEEDED)]


def test_a_rollback_waits_for_a_person_where_the_environment_says_so(
    session: Session, env: Environment
) -> None:
    env.gate_config = {**env.gate_config, "rollback_requires_approval": True}
    dep = approved(session, env)
    orch = orchestrator(session, health=ScriptedHealthChecker([False, True]))

    assert orch.advance(dep.id) is DeploymentState.ROLLING_BACK
    rollback = orch.repo.rollback_for(dep.id)
    assert rollback is not None and rollback.state is DeploymentState.AWAITING_APPROVAL

    orch.engine.transition(rollback.id, DeploymentEvent(type=DeploymentEventType.REJECT))
    assert orch.advance(dep.id) is DeploymentState.FAILED


def test_a_rollback_that_fails_its_check_fails_and_rolls_back_no_further(
    session: Session, env: Environment
) -> None:
    dep = approved(session, env)

    state = orchestrator(session, health=ScriptedHealthChecker([False])).advance(dep.id)

    assert state is DeploymentState.FAILED
    assert dep.failure_reason == "rollback deployment did not succeed"


def test_a_canary_whose_health_check_was_removed_is_aborted_not_passed(
    session: Session, env: Environment
) -> None:
    dep = make_deployment(session, env, "new222", state=DeploymentState.CANARY)
    dep.rollout = {"strategy": "canary", "evaluations": []}
    env.health_check = {"kind": "none"}

    state = orchestrator(session).advance(dep.id)

    assert state is DeploymentState.FAILED
    assert (dep.rollout or {})["decision"] == "aborted"
