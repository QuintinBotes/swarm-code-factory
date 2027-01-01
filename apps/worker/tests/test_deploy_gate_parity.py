"""The API and the worker decide a deployment alike, from the repository's own rules (#612)."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services import deploy_gate
from scf_api.services.deployment_service import DeploymentService
from scf_contracts.deployment import (
    DeploymentDTO,
    DeploymentRequest,
    DeploymentState,
    DeploymentTrigger,
)
from scf_db.base import Base
from scf_db.models import Project, Workspace
from scf_db.models.deployment import Environment, EnvironmentPipeline
from scf_deploy.repository import DeploymentRepository
from scf_worker.tasks import deployments as tasks

WS_ID = uuid.uuid4()
SHA = "a" * 40
CHECK = {"name": "build", "status": "completed"}


class FakeGitHub:
    """The repository, read as the workspace's App."""

    policy: bytes | None = None
    conclusion = "success"

    def __enter__(self) -> FakeGitHub:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def default_branch_file(self, repo: str, path: str) -> bytes | None:
        return self.policy

    def on_default_branch(self, repo: str, commit_sha: str) -> bool:
        return True

    def check_runs_for_ref(self, repo: str, ref: str) -> list[dict[str, Any]]:
        return [{**CHECK, "conclusion": self.conclusion}]


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(deploy_gate, "workspace_github_client", lambda *a, **kw: fake)
    return fake


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> sessionmaker[Session]:
    # A file: the gate reads in a session of its own while the deployment's is open.
    engine = create_engine(f"sqlite:///{tmp_path / 'db'}")
    Base.metadata.create_all(engine)
    made = sessionmaker(bind=engine, expire_on_commit=False)
    with made() as s:
        s.add(Workspace(id=WS_ID, name="Acme", slug="acme"))
        s.commit()
    monkeypatch.setattr(tasks, "_session_factory", lambda: made)
    return made


def _project(factory: sessionmaker[Session], required: list[str]) -> uuid.UUID:
    """A project of its own whose pipeline asks for no approval."""
    with factory() as s:
        project = Project(workspace_id=WS_ID, name="API", key=uuid.uuid4().hex[:8])
        s.add(project)
        s.flush()
        pipeline = EnvironmentPipeline(workspace_id=WS_ID, project_id=project.id, repo_id="org/api")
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
                gate_config={"required_checks": required},
                provider_config={"provider": "null"},
                health_check={"kind": "none"},
            )
        )
        s.commit()
        return project.id


def _by_api(factory: sessionmaker[Session], project: uuid.UUID, req: DeploymentRequest) -> Any:
    return DeploymentService(session_factory=factory).request_deployment(
        ws=WS_ID, project_id=project, request=req, initiated_by="user:x"
    )


def _by_request_task(
    factory: sessionmaker[Session], project: uuid.UUID, req: DeploymentRequest
) -> Any:
    made = tasks.request_deployment_task(
        str(WS_ID), str(project), req.model_dump(mode="json"), "user:x"
    )
    return _read(factory, uuid.UUID(made))


def _by_requester(
    factory: sessionmaker[Session], project: uuid.UUID, req: DeploymentRequest
) -> Any:
    return tasks.CeleryDeploymentRequester(factory, workspace_id=WS_ID).request_promotion(
        project_id=project, request=req, initiated_by="user:x"
    )


def _by_advance_task(
    factory: sessionmaker[Session], project: uuid.UUID, req: DeploymentRequest
) -> Any:
    with factory() as s:
        repo = DeploymentRepository(s, workspace_id=WS_ID)
        pipeline = repo.get_pipeline_for_project(project)
        assert pipeline is not None
        env = repo.environments(pipeline.id)[0]
        dep = repo.create_deployment(
            project_id=project,
            pipeline_id=pipeline.id,
            environment_id=env.id,
            environment_name=env.name,
            repo_id=pipeline.repo_id,
            commit_sha=req.commit_sha,
            trigger=req.trigger,
            initiated_by="user:x",
            state=DeploymentState.REQUESTED,
        )
        s.commit()
        made = dep.id
    tasks.advance_deployment(str(made), str(WS_ID))
    return _read(factory, made)


def _read(factory: sessionmaker[Session], deployment_id: uuid.UUID) -> DeploymentDTO:
    with factory() as s:
        repo = DeploymentRepository(s, workspace_id=WS_ID)
        return DeploymentDTO.model_validate(repo.get_or_404(deployment_id))


AGENT_ALLOWED = "{allow_agent_deploy: true, environments: [dev]}"


@pytest.mark.parametrize(
    "by", [_by_api, _by_request_task, _by_requester, _by_advance_task], ids=lambda f: f.__name__
)
@pytest.mark.parametrize(
    ("rules", "given", "state", "reason"),
    [
        ("{environments: [dev]}", {}, "succeeded", ""),
        ("{restricted_environments: [dev]}", {}, "awaiting_approval", ""),
        ("{environments: [staging]}", {}, "gate_rejected", "not declared in deploy_rules"),
        ("[", {}, "gate_rejected", "it is not a valid policy"),
        (None, {}, "succeeded", ""),
        (None, {"trigger": DeploymentTrigger.AGENT}, "awaiting_approval", ""),
        ("{environments: [dev]}", {"trigger": DeploymentTrigger.AGENT}, "awaiting_approval", ""),
        (AGENT_ALLOWED, {"trigger": DeploymentTrigger.AGENT}, "succeeded", ""),
        (None, {"conclusion": "failure"}, "gate_rejected", "ci_failed: build"),
        (None, {"required": ["spec_validated"]}, "gate_rejected", "met its spec"),
        (None, {"required": ["security_clean"]}, "gate_rejected", "security findings"),
    ],
)
def test_every_way_to_start_a_deployment_gets_the_same_decision(
    by: Any,
    rules: str | None,
    given: dict[str, Any],
    state: str,
    reason: str,
    factory: sessionmaker[Session],
    github: FakeGitHub,
) -> None:
    github.policy = f"repo_id: api\ndeploy_rules: {rules}".encode() if rules else None
    github.conclusion = given.get("conclusion", "success")
    project = _project(factory, given.get("required", ["ci_green"]))

    made = by(
        factory,
        project,
        DeploymentRequest(
            environment="dev",
            commit_sha=SHA,
            trigger=given.get("trigger", DeploymentTrigger.MANUAL),
        ),
    )

    assert made.state == state, made.failure_reason
    assert reason in (made.failure_reason or "")
