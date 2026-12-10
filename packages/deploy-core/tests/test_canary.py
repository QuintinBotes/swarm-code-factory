"""A health-gated canary rollout for a change whose risk class requires one (#226)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from conftest import (
    APPROVER_ID,
    WS_ID,
    FakeGitHub,
    FakePolicyReader,
    FakeValidationReader,
    make_deployment,
    seed_pipeline,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_contracts.testing import RecordingRiskReader
from scf_db.models import Page
from scf_db.models.deployment import Deployment
from scf_deploy.engine import DeploymentStateMachine
from scf_deploy.freeze import FakeClock
from scf_deploy.health import ScriptedHealthChecker
from scf_deploy.orchestrator import DeploymentOrchestrator
from scf_deploy.providers import NullDeployProvider
from scf_deploy.repository import DeploymentRepository
from scf_deploy.schemas import DeployStatus, HealthCheckResult, HealthCheckSpec
from scf_deploy.states import (
    DeploymentEvent,
    DeploymentEventType,
    DeploymentKind,
    DeploymentState,
    HealthStatus,
)

HTTP_CHECK = {"kind": "http", "url": "http://app.test/health"}


class NoHealthData:
    """A health source with nothing to report yet."""

    def check(self, spec: HealthCheckSpec, *, deployment_id: uuid.UUID) -> HealthCheckResult:
        return HealthCheckResult(status=HealthStatus.UNKNOWN, attempts=1, detail="no samples")


class Audit:
    def __init__(self) -> None:
        self.entries: list[tuple[str, uuid.UUID, dict[str, Any]]] = []

    def __call__(self, action: str, dep: Deployment, metadata: dict[str, Any]) -> None:
        self.entries.append((action, dep.id, metadata))


class Canary:
    """A dev deploy of ``new222`` over a live ``old111``, its change's class enforced."""

    def __init__(
        self,
        session: Session,
        project_id: uuid.UUID,
        *,
        health: Any,
        deploy_mode: str = "gated",
        native_rollback: bool = True,
        health_check: dict[str, Any] | None = None,
        **gate: Any,
    ) -> None:
        seeded = seed_pipeline(session, project_id=project_id, gate_overrides={"dev": gate})
        self.env = seeded["env"]["dev"]
        self.env.health_check = HTTP_CHECK if health_check is None else health_check
        make_deployment(
            session,
            self.env,
            "old111",
            state=DeploymentState.SUCCEEDED,
            finished_at=datetime(2026, 6, 20, tzinfo=UTC),
        )
        self.session = session
        self.provider = NullDeployProvider(native_rollback=native_rollback)
        self.clock = FakeClock(datetime(2026, 6, 24, 12, 0, tzinfo=UTC))
        self.audit = Audit()
        self.orch = DeploymentOrchestrator(
            session,
            workspace_id=WS_ID,
            provider_resolver=lambda cfg: self.provider,
            health_resolver=lambda cfg: health,
            policy=FakePolicyReader(),
            ci=FakeGitHub(),
            validation=FakeValidationReader(),
            clock=self.clock,
            risk=RecordingRiskReader("enforcing", deploy_mode=deploy_mode),
            audit=self.audit,
        )
        self.repo = DeploymentRepository(session, workspace_id=WS_ID)
        self.dep = make_deployment(session, self.env, "new222")

    def start(self) -> DeploymentState:
        """Request, approve (the class asks for approvals too) and advance."""
        state = self.orch.advance(self.dep.id)
        if state is not DeploymentState.AWAITING_APPROVAL:
            return state
        self.repo.add_approval(self.dep.id, approver_user_id=APPROVER_ID, decision="approve")
        DeploymentStateMachine(self.session, workspace_id=WS_ID).transition(
            self.dep.id, DeploymentEvent(type=DeploymentEventType.APPROVE)
        )
        return self.orch.advance(self.dep.id)

    def transitions(self) -> list[tuple[str, str, dict[str, Any]]]:
        return [(t.event, t.to_state, t.payload) for t in self.repo.transitions(self.dep.id)]

    def rollbacks(self) -> list[Deployment]:
        return [
            d
            for d in self.repo.list_deployments(project_id=self.dep.project_id)
            if d.kind == DeploymentKind.ROLLBACK
        ]


def test_a_class_that_requires_a_gated_rollout_is_promoted_once_its_signals_hold(
    session: Session, project_id: uuid.UUID
) -> None:
    canary = Canary(session, project_id, health=ScriptedHealthChecker([True]))

    assert canary.start() is DeploymentState.SUCCEEDED

    rollout = canary.dep.rollout or {}
    assert (rollout["strategy"], rollout["decision"]) == ("canary", "promoted")
    assert [e["status"] for e in rollout["evaluations"]] == ["passing"] * 3
    steps = canary.transitions()
    assert ("deploy_succeeded", "canary") in [(e, s) for e, s, _ in steps]
    event, state, payload = steps[-1]
    assert (event, state) == ("canary_promoted", "succeeded")
    assert payload["evaluations"] == rollout["evaluations"]
    assert canary.repo.currently_deployed(canary.env.id).commit_sha == "new222"


@pytest.mark.parametrize("mode", ["auto", None])
def test_a_class_that_allows_direct_promotion_follows_todays_path(
    session: Session, project_id: uuid.UUID, mode: str | None
) -> None:
    canary = Canary(session, project_id, health=ScriptedHealthChecker([True]), deploy_mode="auto")
    if mode is None:  # no classification at all
        canary.orch.evaluator.risk = None

    assert canary.start() is DeploymentState.SUCCEEDED

    assert canary.dep.rollout is None
    assert "canary" not in [s for _, s, _ in canary.transitions()]
    assert "verifying" in [s for _, s, _ in canary.transitions()]


@pytest.mark.parametrize("auto_rollback", [True, False])
def test_a_breach_aborts_and_restores_the_previous_version_whatever_auto_rollback_says(
    session: Session, project_id: uuid.UUID, auto_rollback: bool
) -> None:
    # The canary's first evaluation fails; the restored version then verifies healthy.
    canary = Canary(
        session,
        project_id,
        health=ScriptedHealthChecker([True, False, True]),
        auto_rollback=auto_rollback,
    )

    assert canary.start() is DeploymentState.ROLLED_BACK

    rollout = canary.dep.rollout or {}
    assert rollout["decision"] == "aborted"
    assert rollout["breach"] == "health check failing: scripted fail"
    [rollback] = canary.rollbacks()
    assert (rollback.commit_sha, rollback.state) == ("old111", DeploymentState.SUCCEEDED)
    assert canary.provider.triggered[-1].commit_sha == "old111"
    breached = [p for e, _, p in canary.transitions() if e == "canary_breached"]
    assert breached == [{"signal": rollout["breach"], "provider_can_restore": True}]
    assert canary.audit.entries == [
        (
            "deployment.canary_aborted",
            canary.dep.id,
            {"signal": rollout["breach"], "rollback": "rolled_back", "state": "rolled_back"},
        )
    ]
    assert session.scalars(select(Page)).all() == []  # restored: nobody is woken (#625)


def test_missing_health_data_is_waited_out_then_breaches_after_the_grace_period(
    session: Session, project_id: uuid.UUID
) -> None:
    canary = Canary(
        session, project_id, health=NoHealthData(), native_rollback=False, canary={"grace_s": 60}
    )

    assert canary.start() is DeploymentState.CANARY
    canary.clock.set(canary.clock.now() + timedelta(seconds=59))
    assert canary.orch.advance(canary.dep.id) is DeploymentState.CANARY
    canary.clock.set(canary.clock.now() + timedelta(seconds=1))
    assert canary.orch.advance(canary.dep.id) is DeploymentState.FAILED

    rollout = canary.dep.rollout or {}
    assert [e["status"] for e in rollout["evaluations"]] == ["unknown"] * 3
    assert "no health data 60s into the canary, past its 60s grace period" in rollout["breach"]


def test_a_canary_with_no_health_check_is_refused_at_request_time_with_a_reason(
    session: Session, project_id: uuid.UUID
) -> None:
    canary = Canary(
        session, project_id, health=ScriptedHealthChecker([True]), health_check={"kind": "none"}
    )

    assert canary.orch.advance(canary.dep.id) is DeploymentState.GATE_REJECTED

    assert "requires a canary rollout, which needs a health check" in (
        canary.dep.failure_reason or ""
    )
    assert canary.provider.triggered == []


def test_a_breach_the_provider_cannot_restore_fails_for_a_person_and_is_never_rolled_back(
    session: Session, project_id: uuid.UUID
) -> None:
    canary = Canary(
        session, project_id, health=ScriptedHealthChecker([False]), native_rollback=False
    )

    assert canary.start() is DeploymentState.FAILED

    assert "a person must restore it" in (canary.dep.failure_reason or "")
    assert canary.rollbacks() == []
    assert "rolled_back" not in [s for _, s, _ in canary.transitions()]
    assert canary.audit.entries[0][2]["rollback"] == "needs_person"
    [page] = session.scalars(select(Page))
    assert (page.reason, page.key) == ("canary_restore_failed", f"deployment:{canary.dep.id}")
    assert canary.repo.currently_deployed(canary.env.id).commit_sha == "old111"


@pytest.mark.parametrize(("result", "pages"), [("success", 0), ("failure", 1)])
def test_a_restore_under_way_pages_nobody_until_it_fails(
    session: Session, project_id: uuid.UUID, result: str, pages: int
) -> None:
    """#625: a provider takes its time to restore (#612)."""
    canary = Canary(session, project_id, health=ScriptedHealthChecker([False, True]))
    canary.provider = NullDeployProvider(
        [
            DeployStatus(state="success", finished=True),
            DeployStatus(state="in_progress", finished=False),
            DeployStatus(state="in_progress", finished=False),
            DeployStatus(state=result, finished=True),
        ],
        native_rollback=True,
    )

    assert canary.start() is DeploymentState.ROLLING_BACK
    assert session.scalars(select(Page)).all() == []

    canary.orch.advance(canary.dep.id)
    assert len(session.scalars(select(Page)).all()) == pages
