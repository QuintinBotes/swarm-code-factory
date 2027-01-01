"""A merged change goes through its environments under a standing authorisation (#623)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services import deploy_gate
from scf_api.services.deployment_service import DeploymentService
from scf_contracts import GateRequirements, RiskClass
from scf_contracts.deployment import DeploymentState, DeploymentTrigger
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    ApprovalRequest,
    AuditLog,
    ChangeOutcome,
    FactoryPause,
    FactoryStop,
    Project,
    RepositoryConnection,
    RiskClassification,
    RunIntervention,
    Task,
    User,
    WorkflowRun,
    Workspace,
)
from scf_db.models.deployment import Deployment, Environment, EnvironmentPipeline
from scf_db.models.enums import ApprovalGate, ApprovalStatus
from scf_deploy.health import ScriptedHealthChecker
from scf_deploy.repository import DeploymentRepository
from scf_worker.tasks import deployments as tasks

WS_ID, PERSON, APPROVER = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
REPO = "org/api"
SHA = "a" * 40
NOW = datetime.now(UTC)
MERGED_AT = NOW - timedelta(minutes=5)
YESTERDAY = NOW - timedelta(days=1)


class FakeGitHub:
    """The repository, read as the workspace's App."""

    policy: bytes | None = None
    status = "completed"

    def __enter__(self) -> FakeGitHub:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def default_branch_file(self, repo: str, path: str) -> bytes | None:
        return self.policy

    def on_default_branch(self, repo: str, commit_sha: str) -> bool:
        return True

    def check_runs_for_ref(self, repo: str, ref: str) -> list[dict[str, Any]]:
        return [{"name": "build", "status": self.status, "conclusion": "success"}]


@pytest.fixture(autouse=True)
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setattr(deploy_gate, "workspace_github_client", lambda *a, **kw: fake)
    return fake


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    """A low-risk change merged five minutes ago, and a pipeline that deploys each merge."""
    # A file: the gate reads in a session of its own while the deployment's is open.
    engine = create_engine(f"sqlite:///{tmp_path / 'db'}")
    Base.metadata.create_all(engine)
    made = sessionmaker(bind=engine, expire_on_commit=False)
    with made() as s:
        s.add(Workspace(id=WS_ID, name="Acme", slug="acme"))
        s.flush()
        for uid in (PERSON, APPROVER):
            s.add(User(id=uid, workspace_id=WS_ID, email=f"{uid}@a.test", name="P", role="member"))
        s.add(RepositoryConnection(workspace_id=WS_ID, repo_id="1", name=REPO))
        project = Project(workspace_id=WS_ID, name="API", key="API")
        s.add(project)
        s.flush()
        task = Task(
            workspace_id=WS_ID,
            project_id=project.id,
            key="API-1",
            title="Small change",
            repo_targets=[{"repo": REPO, "base_branch": "main"}],
        )
        s.add(task)
        s.flush()
        run = WorkflowRun(workspace_id=WS_ID, task_id=task.id, engine_backend="temporal")
        s.add(run)
        s.flush()
        agent_run = AgentRun(workspace_id=WS_ID, task_id=task.id, workflow_run_id=run.id)
        s.add(agent_run)
        s.flush()
        s.add(_classified(RiskClass.LOW, agent_run.id, run.id))
        s.add(
            ChangeOutcome(
                workspace_id=WS_ID,
                agent_run_id=agent_run.id,
                repo_full_name=REPO,
                pr_number=7,
                outcome="landed",
                outcome_at=MERGED_AT,
                merge_commit_sha=SHA,
            )
        )
        pipeline = EnvironmentPipeline(
            workspace_id=WS_ID,
            project_id=project.id,
            repo_id=f"github.com/{REPO}",
            updated_at=YESTERDAY,
        )
        s.add(pipeline)
        s.flush()
        for rank, name in enumerate(("dev", "staging")):
            s.add(
                Environment(
                    workspace_id=WS_ID,
                    pipeline_id=pipeline.id,
                    name=name,
                    rank=rank,
                    is_restricted=False,
                    requires_approval=name == "staging",
                    gate_config={"required_checks": ["ci_green"], "auto_promote_on_merge": True},
                    provider_config={"provider": "null"},
                    health_check={"kind": "http", "url": "http://app.test/health"},
                )
            )
        s.commit()
    return made


def _classified(
    risk: RiskClass,
    agent_run_id: uuid.UUID | None = None,
    workflow_run_id: uuid.UUID | None = None,
    **over: Any,
) -> RiskClassification:
    asks = GateRequirements(
        risk_class=risk, approvals=0, deploy_mode="auto", red_team=False, self_eval=False
    )
    row = {
        "workspace_id": WS_ID,
        "commit_sha": "b" * 40,
        "derived_class": risk,
        "final_class": risk,
        "enforcement_mode": "shadow",
        "class_requirements": {risk.value: asks.model_dump(mode="json")},
    }
    return RiskClassification(
        agent_run_id=agent_run_id, workflow_run_id=workflow_run_id, **{**row, **over}
    )


def _authorise(
    factory: sessionmaker[Session],
    status: ApprovalStatus = ApprovalStatus.APPROVED,
    *,
    decided: bool = True,
    gate: ApprovalGate = ApprovalGate.DEPLOY,
    **payload: str,
) -> uuid.UUID:
    asked = {"repository": REPO, "environment": "staging", "risk_class": "low", **payload}
    with factory() as s:
        row = ApprovalRequest(
            workspace_id=WS_ID,
            subject_type="auto_deploy",
            gate=gate,
            status=status,
            payload=asked,
            decided_by_id=PERSON if decided else None,
            decided_at=datetime.now(UTC),
        )
        s.add(row)
        s.commit()
        return row.id


def _change(factory: sessionmaker[Session], model: Any, **values: Any) -> None:
    """Set ``values`` on the one row of ``model``; on staging's, for an environment."""
    with factory() as s:
        query = select(model).where(model.name == "staging") if model is Environment else None
        row = s.scalars(select(model) if query is None else query).one()
        for name, value in values.items():
            setattr(row, name, value)
        s.commit()


def _gate(factory: sessionmaker[Session], **values: Any) -> None:
    with factory() as s:
        config = s.scalars(select(Environment.gate_config).where(Environment.rank == 1)).one()
    _change(factory, Environment, gate_config={**config, **values})


def _promote(factory: sessionmaker[Session], *, health: list[bool] | None = None) -> dict[str, Any]:
    """One run of the worker's timer, and each environment's deployment after it."""
    checker = ScriptedHealthChecker(health or [True])
    tasks.promote_merged_sync(factory, health_resolver=lambda config: checker)
    with factory() as s:
        found = s.scalars(select(Deployment).where(Deployment.commit_sha == SHA)).all()
    assert len({d.environment_name for d in found}) == len(found)  # each once
    return {d.environment_name: d for d in found}


def _states(factory: sessionmaker[Session], **kw: Any) -> dict[str, str]:
    return {name: d.state.value for name, d in _promote(factory, **kw).items()}


WAITS = {"dev": "succeeded", "staging": "awaiting_approval"}
DEPLOYS = {"dev": "succeeded", "staging": "succeeded"}


# ------------------------------------------------------------ the standing authorisation
@pytest.mark.parametrize("risk", [RiskClass.MINIMAL, RiskClass.LOW])
def test_a_merged_change_deploys_under_a_standing_authorisation(
    factory: sessionmaker[Session], risk: RiskClass
) -> None:
    _change(factory, RiskClassification, derived_class=risk, final_class=risk)
    given = _authorise(factory, risk_class=risk.value)

    made = _promote(factory)

    assert {name: d.state.value for name, d in made.items()} == DEPLOYS
    staging = made["staging"]
    assert staging.trigger is DeploymentTrigger.AUTO_PROMOTE
    with factory() as s:
        repo = DeploymentRepository(s, workspace_id=WS_ID)
        assert repo.approvals(staging.id) == []
        [passed] = [t for t in repo.transitions(staging.id) if t.event == "gate_passed"]
        classified = s.scalars(select(RiskClassification.id)).one()
        audited = s.execute(
            select(AuditLog.action, AuditLog.target_id, AuditLog.details).order_by(AuditLog.seq)
        ).all()
    release = {
        "authorisation_id": str(given),
        "classification_id": str(classified),
        "risk_class": risk.value,
    }
    assert passed.payload == release
    assert (staging.rollout["strategy"], staging.rollout["release"]) == ("canary", release)
    assert [(action, target) for action, target, _ in audited] == [
        ("deployment.released", staging.id),
        ("deployment.canary_promoted", staging.id),
    ]
    assert all(release.items() <= details.items() for _, _, details in audited)
    assert audited[-1].details["verdict"] == "promoted"


def test_an_aborted_canary_is_audited_with_what_released_it(factory: sessionmaker[Session]) -> None:
    given = _authorise(factory)
    # The staging canary's first evaluation fails.
    assert _states(factory, health=[True, False])["staging"] == "failed"

    with factory() as s:
        [details] = s.scalars(
            select(AuditLog.details).where(AuditLog.action == "deployment.canary_aborted")
        )
    assert (details["authorisation_id"], details["risk_class"]) == (str(given), "low")
    assert details["classification_id"] and details["signal"]


def _none(factory: sessionmaker[Session]) -> None:
    pass


@pytest.mark.parametrize(
    "authorise",
    [
        _none,
        lambda f: _authorise(f, repository="org/other"),
        lambda f: _authorise(f, environment="dev"),
        lambda f: _authorise(f, risk_class="minimal"),
        lambda f: _authorise(f, decided=False),
        lambda f: _authorise(f, gate=ApprovalGate.PLAN),  # not a deploy approval
        lambda f: _authorise(f, ApprovalStatus.PENDING, decided=False),
        lambda f: (_authorise(f), _authorise(f, ApprovalStatus.REJECTED)),  # taken back
    ],
)
def test_without_an_authorisation_for_it_a_merged_change_waits(
    factory: sessionmaker[Session], authorise: Callable[[sessionmaker[Session]], object]
) -> None:
    authorise(factory)
    assert _states(factory) == WAITS


@pytest.mark.parametrize("risk", [RiskClass.HIGH, RiskClass.CRITICAL])
def test_a_change_above_low_always_waits(factory: sessionmaker[Session], risk: RiskClass) -> None:
    _authorise(factory, risk_class=risk.value)
    _change(factory, RiskClassification, derived_class=risk, final_class=risk)
    assert _states(factory) == WAITS


def _later_attempt(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        run = s.scalars(select(WorkflowRun.id)).one()
        # After the first one's, also when the suite began hours ago.
        later = datetime.now(UTC) + timedelta(hours=1)
        s.add(_classified(RiskClass.HIGH, None, run, created_at=later))
        s.commit()


def _foreign_commit(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        s.add(
            RunIntervention(
                workspace_id=WS_ID,
                agent_run_id=s.scalars(select(AgentRun.id)).one(),
                kind="foreign_commit",
                source_key="commit:x",
                occurred_at=MERGED_AT,
            )
        )
        s.commit()


@pytest.mark.parametrize(
    "change",
    [
        lambda f: _change(f, RiskClassification, fallback_applied=True),
        lambda f: _change(f, RiskClassification, derived_class=RiskClass.HIGH),
        _later_attempt,
        _foreign_commit,
        lambda f: _gate(f, min_approvals=2),
        lambda f: _gate(f, approver_user_ids=[str(APPROVER)]),
        lambda f: _change(f, Environment, is_restricted=True),
        lambda f: _change(f, Environment, health_check={"kind": "none"}),
    ],
    ids=[
        "unreadable diff",
        "derived above final",
        "a later attempt is high",
        "commits of someone else",
        "two approvals",
        "another approver",
        "restricted",
        "no health check",
    ],
)
def test_where_an_authorisation_does_not_reach_a_merged_change_waits(
    factory: sessionmaker[Session], change: Callable[[sessionmaker[Session]], None]
) -> None:
    _authorise(factory)
    change(factory)
    assert _states(factory) == WAITS


def test_the_policys_restricted_environments_always_wait(
    factory: sessionmaker[Session], github: FakeGitHub
) -> None:
    _authorise(factory)
    github.policy = (
        b"repo_id: org/api\ndeploy_rules:\n  environments: [dev]\n"
        b"  restricted_environments: [staging]\n"
    )
    assert _states(factory) == WAITS


def test_an_authorisation_releases_no_deployment_a_person_asks_for(
    factory: sessionmaker[Session],
) -> None:
    _authorise(factory)
    _gate(factory, auto_promote_on_merge=False)
    assert _states(factory) == {"dev": "succeeded"}
    with factory() as s:
        project_id = s.scalars(select(Project.id)).one()

    asked = tasks.request_deployment_sync(
        factory,
        workspace_id=WS_ID,
        project_id=project_id,
        request=tasks.DeploymentRequest(
            environment="staging", commit_sha=SHA, trigger=DeploymentTrigger.AUTO_PROMOTE
        ),
        initiated_by=f"user:{PERSON}",
        health_resolver=lambda config: ScriptedHealthChecker([True]),
    )

    assert asked is not None
    assert asked.state is DeploymentState.AWAITING_APPROVAL


# ------------------------------------------------------------------------ a pause
@pytest.mark.parametrize("scope", ["workspace", "repository", "stop", "override"])
def test_a_pause_holds_what_would_deploy_without_a_person(
    factory: sessionmaker[Session], scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _authorise(factory)
    _gate(factory, auto_promote_on_merge=False)
    assert _states(factory) == {"dev": "succeeded"}
    _gate(factory, auto_promote_on_merge=True)
    if scope == "override":
        monkeypatch.setenv("SCF_AUTONOMY_DISABLED", "true")
    elif scope == "stop":
        with factory() as s:
            s.add(FactoryStop(reason="incident", paused_by="cli:ops", paused_at=NOW))
            s.commit()
    else:
        with factory() as s:
            repository = s.scalars(select(RepositoryConnection.id)).one()
            s.add(
                FactoryPause(
                    workspace_id=WS_ID,
                    repository_connection_id=repository if scope == "repository" else None,
                    reason="bad release",
                    paused_by="user",
                    paused_at=NOW,
                )
            )
            s.commit()

    assert _states(factory) == {"dev": "succeeded"}  # the timer asks for nothing

    # And what is asked for anyway waits for a person.
    with factory() as s:
        project_id = s.scalars(select(Project.id)).one()
    made = DeploymentService(session_factory=factory).auto_promote_on_merge(
        ws=WS_ID, project_id=project_id, repo_id=f"github.com/{REPO}", commit_sha=SHA
    )
    assert made is not None
    assert (made.environment_name, made.state.value) == ("staging", "awaiting_approval")


def test_a_held_promotion_goes_on_when_the_factory_resumes(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _authorise(factory)
    monkeypatch.setenv("SCF_AUTONOMY_DISABLED", "true")
    assert _states(factory) == {}

    monkeypatch.delenv("SCF_AUTONOMY_DISABLED")
    assert _states(factory) == DEPLOYS


# ---------------------------------------------------------------- what is promoted
def test_a_stage_that_does_not_opt_in_ends_the_promotion(factory: sessionmaker[Session]) -> None:
    _authorise(factory)
    _gate(factory, auto_promote_on_merge=False)

    assert _states(factory) == {"dev": "succeeded"}
    _gate(factory, auto_promote_on_merge=True)
    assert _states(factory) == DEPLOYS


def test_a_merged_change_waits_for_its_ci(
    factory: sessionmaker[Session], github: FakeGitHub
) -> None:
    _authorise(factory)
    github.status = "in_progress"
    assert _states(factory) == {}

    github.status = "completed"
    assert _states(factory) == DEPLOYS
    assert _states(factory) == DEPLOYS  # and is deployed once


def _deployed_by_hand(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        env = s.scalars(select(Environment).where(Environment.rank == 0)).one()
        DeploymentRepository(s, workspace_id=WS_ID).create_deployment(
            project_id=s.scalars(select(Project.id)).one(),
            pipeline_id=env.pipeline_id,
            environment_id=env.id,
            environment_name=env.name,
            repo_id=REPO,
            commit_sha="c" * 40,
            initiated_by=f"user:{PERSON}",
            state=DeploymentState.SUCCEEDED,
        )
        s.commit()


@pytest.mark.parametrize(
    "change",
    [
        lambda f: _change(f, EnvironmentPipeline, enabled=False, updated_at=YESTERDAY),
        lambda f: _change(f, EnvironmentPipeline, updated_at=NOW),
        lambda f: _change(f, ChangeOutcome, outcome="closed"),
        lambda f: _change(f, ChangeOutcome, reverted_at=NOW),
        lambda f: _change(f, ChangeOutcome, repo_full_name="org/other"),
        lambda f: _change(f, Task, repo_targets=[{"repo": REPO, "base_branch": "release/1"}]),
        _deployed_by_hand,
    ],
    ids=[
        "disabled pipeline",
        "merged before the pipeline was saved",
        "closed",
        "reverted",
        "another repository",
        "another branch",
        "a person has deployed since",
    ],
)
def test_what_is_not_promoted(
    factory: sessionmaker[Session], change: Callable[[sessionmaker[Session]], None]
) -> None:
    _authorise(factory)
    change(factory)

    assert _states(factory) == {}


def test_the_timer_that_resumes_deployments_promotes_merged_changes(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tasks, "_session_factory", lambda: factory)
    with factory() as s:
        for env in s.scalars(select(Environment)):
            env.health_check = {"kind": "none"}
        s.commit()

    tasks.resume_waiting()

    with factory() as s:
        assert s.scalar(select(func.count()).select_from(Deployment)) == 2
