"""Worker deployment driver — request_deployment_sync + CeleryDeploymentRequester."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts import GateRequirements, RiskClass, RiskRules
from scf_contracts.deployment import DeploymentRequest, DeploymentState
from scf_contracts.dtos import DeployRules
from scf_db.base import Base
from scf_db.models import Project, RiskClassification, User, Workspace
from scf_db.models.deployment import Environment, EnvironmentPipeline
from scf_deploy.errors import GateBlockedError
from scf_deploy.health import NullHealthChecker
from scf_deploy.orchestrator import DeploymentOrchestrator
from scf_deploy.providers import NullDeployProvider
from scf_deploy.repository import DeploymentRepository
from scf_deploy.schemas import GateConfig
from scf_worker.celery_app import celery_app
from scf_worker.tasks import deployments as deployments_task
from scf_worker.tasks.deployments import (
    CeleryDeploymentRequester,
    request_deployment_sync,
    resume_waiting_sync,
)

WS_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
REPO_ID = "github.com/org/api"


class _Policy:
    def __init__(self, risk: RiskRules | None = None) -> None:
        self.risk = risk

    def deploy_rules(self, repo_id: str) -> DeployRules:
        return DeployRules(environments=["dev"], restricted_environments=["staging"])

    def risk_rules(self, repo_id: str) -> RiskRules | None:
        return self.risk

    def on_default_branch(self, repo_id: str, commit_sha: str) -> bool:
        return True


class _CI:
    def get_combined_status(self, repo_id: str, commit_sha: str) -> str:
        return "success"


@pytest.fixture
def seeded() -> tuple[sessionmaker[Session], uuid.UUID]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as s:
        s.add(Workspace(id=WS_ID, name="Acme", slug="acme"))
        s.flush()
        s.add(User(id=USER_ID, workspace_id=WS_ID, email="d@a.test", name="D", role="member"))
        project = Project(workspace_id=WS_ID, name="API", key="API")
        s.add(project)
        s.flush()
        pipeline = EnvironmentPipeline(workspace_id=WS_ID, project_id=project.id, repo_id=REPO_ID)
        s.add(pipeline)
        s.flush()
        s.add(
            Environment(
                workspace_id=WS_ID,
                pipeline_id=pipeline.id,
                name="dev",
                rank=0,
                is_restricted=False,
                requires_approval=False,
                gate_config=GateConfig(required_checks=["ci_green"]).model_dump(mode="json"),
                provider_config={"provider": "null"},
                # Checked, so a change whose class requires a canary can deploy here (#226).
                health_check={"kind": "http", "url": "http://dev.test/health"},
            )
        )
        s.commit()
        pid = project.id
    return factory, pid


def test_request_deployment_sync_drives_to_succeeded(seeded) -> None:
    factory, project_id = seeded
    dto = request_deployment_sync(
        factory,
        workspace_id=WS_ID,
        project_id=project_id,
        request=DeploymentRequest(environment="dev", commit_sha="abc123"),
        initiated_by="system:auto_promote",
        policy=_Policy(),
        ci=_CI(),
        health_resolver=lambda config: NullHealthChecker(),
    )
    assert dto is not None
    assert dto.state == DeploymentState.SUCCEEDED


def test_requester_protocol(seeded) -> None:
    factory, project_id = seeded
    requester = CeleryDeploymentRequester(factory, workspace_id=WS_ID)
    dto = requester.request_promotion(
        project_id=project_id,
        request=DeploymentRequest(environment="dev", commit_sha="abc123"),
        initiated_by="system:auto_promote",
    )
    # No policy/ci wired -> ci_green cannot confirm -> gate_rejected (fail-closed).
    assert dto is not None
    assert dto.state == DeploymentState.GATE_REJECTED


def test_a_class_its_repository_enforces_as_gated_waits_for_a_person(seeded) -> None:
    """#194: the worker's deploy gate reads the change's classification."""
    factory, project_id = seeded
    gated = GateRequirements(
        risk_class=RiskClass.HIGH, approvals=2, deploy_mode="gated", red_team=False, self_eval=True
    )
    with factory() as s:
        s.add(
            RiskClassification(
                workspace_id=WS_ID,
                commit_sha="abc123",
                derived_class=RiskClass.HIGH,
                final_class=RiskClass.HIGH,
                enforcement_mode="enforcing",
                class_requirements={"high": gated.model_dump(mode="json")},
            )
        )
        s.commit()
    dto = request_deployment_sync(
        factory,
        workspace_id=WS_ID,
        project_id=project_id,
        request=DeploymentRequest(environment="dev", commit_sha="abc123"),
        initiated_by="system:auto_promote",
        policy=_Policy(),
        ci=_CI(),
    )
    assert dto is not None
    assert dto.state == DeploymentState.AWAITING_APPROVAL


class _Host:
    def commit_sha(self, repo: str, ref: str) -> str:
        return {"main": "a" * 40}[ref]


def test_the_worker_resolves_a_branch_to_its_classified_commit(seeded) -> None:
    """#335 criterion 2: the deploy is pinned to the full hash before the gate reads risk."""
    factory, project_id = seeded
    gated = GateRequirements(
        risk_class=RiskClass.HIGH, approvals=2, deploy_mode="gated", red_team=False, self_eval=True
    )
    with factory() as s:
        s.add(
            RiskClassification(
                workspace_id=WS_ID,
                commit_sha="a" * 40,
                derived_class=RiskClass.HIGH,
                final_class=RiskClass.HIGH,
                enforcement_mode="enforcing",
                class_requirements={"high": gated.model_dump(mode="json")},
            )
        )
        s.commit()
    enforcing = _Policy(RiskRules(enforcement="enforcing", default=RiskClass.LOW))

    def deploy(ref: str) -> object:
        return request_deployment_sync(
            factory,
            workspace_id=WS_ID,
            project_id=project_id,
            request=DeploymentRequest(environment="dev", commit_sha=ref),
            initiated_by="system:auto_promote",
            policy=enforcing,
            ci=_CI(),
            commits=_Host(),
        )

    with pytest.raises(GateBlockedError, match="could not be resolved"):
        deploy("gone")
    dto = deploy("main")
    assert dto is not None
    assert (dto.commit_sha, dto.state) == ("a" * 40, DeploymentState.AWAITING_APPROVAL)


def test_unknown_pipeline_returns_none(seeded) -> None:
    factory, _ = seeded
    dto = request_deployment_sync(
        factory,
        workspace_id=WS_ID,
        project_id=uuid.uuid4(),
        request=DeploymentRequest(environment="dev", commit_sha="abc123"),
        initiated_by="x",
    )
    assert dto is None


# --------------------------------------------------------------- registration
def test_deployment_tasks_registered_with_celery() -> None:
    """The task module must be in the celery ``include`` list so the tasks
    register at worker boot — independent of any test-time side-effect import.

    ``loader.import_default_modules()`` is exactly what a real worker calls on
    startup to import ``conf.include``; asserting through it proves the tasks
    resolve from the include list rather than from this file's own import."""
    assert "scf_worker.tasks.deployments" in (celery_app.conf.include or [])
    celery_app.loader.import_default_modules()
    assert "scf.deployments.advance" in celery_app.tasks
    assert "scf.deployments.request" in celery_app.tasks


# ------------------------------------------------------------- task behaviour
def _seed_requested_deployment(factory: sessionmaker[Session], project_id: uuid.UUID) -> uuid.UUID:
    """Persist a bare REQUESTED deployment (no advance) and return its id."""
    with factory() as s:
        repo = DeploymentRepository(s, workspace_id=WS_ID)
        pipeline = repo.get_pipeline_for_project(project_id)
        assert pipeline is not None
        env = repo.get_environment(pipeline.id, "dev")
        assert env is not None
        dep = repo.create_deployment(
            project_id=project_id,
            pipeline_id=pipeline.id,
            environment_id=env.id,
            environment_name=env.name,
            repo_id=pipeline.repo_id,
            commit_sha="abc123",
            initiated_by="system:test",
            state=DeploymentState.REQUESTED,
        )
        s.commit()
        return dep.id


def _spy_on_advance(monkeypatch) -> list[uuid.UUID]:
    calls: list[uuid.UUID] = []
    original = DeploymentOrchestrator.advance

    def _spy(self: DeploymentOrchestrator, deployment_id: uuid.UUID) -> DeploymentState:
        calls.append(deployment_id)
        return original(self, deployment_id)

    monkeypatch.setattr(DeploymentOrchestrator, "advance", _spy)
    return calls


def test_request_task_drives_orchestrator_advance(seeded, monkeypatch) -> None:
    factory, project_id = seeded
    monkeypatch.setattr(deployments_task, "_session_factory", lambda: factory)
    advanced = _spy_on_advance(monkeypatch)

    dep_id = deployments_task.request_deployment_task(
        str(WS_ID),
        str(project_id),
        DeploymentRequest(environment="dev", commit_sha="abc123").model_dump(mode="json"),
        "system:test",
    )

    assert dep_id is not None
    # The task created the deployment and drove it through the orchestrator.
    assert uuid.UUID(dep_id) in advanced
    # No CI reader wired -> ci_green gate fails closed -> terminal GATE_REJECTED.
    with factory() as s:
        state = DeploymentRepository(s, workspace_id=WS_ID).get_or_404(uuid.UUID(dep_id)).state
    assert state == DeploymentState.GATE_REJECTED


def test_advance_task_drives_orchestrator_advance(seeded, monkeypatch) -> None:
    factory, project_id = seeded
    dep_id = _seed_requested_deployment(factory, project_id)
    monkeypatch.setattr(deployments_task, "_session_factory", lambda: factory)
    advanced = _spy_on_advance(monkeypatch)

    result = deployments_task.advance_deployment(str(dep_id), str(WS_ID))

    # The task resumed the FSM via DeploymentOrchestrator.advance() on that id.
    assert dep_id in advanced
    # REQUESTED -> gate-evaluate -> no CI -> GATE_REJECTED (fail-closed).
    assert result == DeploymentState.GATE_REJECTED.value


# ------------------------------------------------------- waiting deployments (#612)
def _set_state(factory: sessionmaker[Session], dep_id: uuid.UUID, state: DeploymentState) -> None:
    with factory() as s:
        DeploymentRepository(s, workspace_id=WS_ID).get_or_404(dep_id).state = state
        s.commit()


def _state(factory: sessionmaker[Session], dep_id: uuid.UUID) -> DeploymentState:
    with factory() as s:
        return DeploymentRepository(s, workspace_id=WS_ID).get_or_404(dep_id).state


@pytest.mark.parametrize(
    ("state", "after"),
    [
        (DeploymentState.DEPLOYING, DeploymentState.SUCCEEDED),
        (DeploymentState.CANARY, DeploymentState.SUCCEEDED),
        (DeploymentState.AWAITING_APPROVAL, DeploymentState.AWAITING_APPROVAL),
    ],
)
def test_resuming_advances_a_deployment_that_waits_for_its_deploy_or_health(
    seeded, state: DeploymentState, after: DeploymentState
) -> None:
    factory, project_id = seeded
    dep_id = _seed_requested_deployment(factory, project_id)
    _set_state(factory, dep_id, state)

    advanced = resume_waiting_sync(
        factory,
        provider_resolver=lambda config: NullDeployProvider(),
        health_resolver=lambda config: NullHealthChecker(),
    )

    assert advanced == (state != after)
    assert _state(factory, dep_id) == after


def test_a_deployment_that_cannot_be_advanced_stays_and_is_tried_again(seeded) -> None:
    factory, project_id = seeded
    dep_id = _seed_requested_deployment(factory, project_id)
    _set_state(factory, dep_id, DeploymentState.VERIFYING)

    def broken(config: dict) -> NullHealthChecker:
        raise RuntimeError("boom")

    assert resume_waiting_sync(factory, health_resolver=broken) == 0
    assert _state(factory, dep_id) == DeploymentState.VERIFYING
    assert resume_waiting_sync(factory, health_resolver=lambda config: NullHealthChecker()) == 1
    assert _state(factory, dep_id) == DeploymentState.SUCCEEDED


@pytest.mark.parametrize(("command", "exit_code"), [("exit 0", 0), ("exit 3", 3), ("sleep 5", 124)])
def test_a_command_check_runs_in_a_sandbox(
    command: str, exit_code: int, tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("SCF_SANDBOX_KIND", "worktree")
    monkeypatch.setenv("SCF_SANDBOX_WORKTREE_ROOT", str(tmp_path))

    assert deployments_task._run_in_sandbox(WS_ID, command, 1) == exit_code

    assert list(tmp_path.iterdir()) == []
