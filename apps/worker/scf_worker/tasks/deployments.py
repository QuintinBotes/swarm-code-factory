"""Deployment worker tasks (F31).

Drives the deployment FSM off the Celery ``deployments`` queue so long deploy/
health work cannot starve indexing/verification workers. The deterministic core
helpers (``request_deployment_sync`` / ``advance_deployment_sync``) are testable
without Celery; the ``@celery_app.task`` wrappers are thin prod seams.

No LangGraph — the deployment FSM is deterministic and has no agent loop.
"""

from __future__ import annotations

import logging
import tempfile
import uuid
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from scf_agent.sandbox import SandboxSettings
from scf_api.observability.audit import AuditCategory
from scf_api.services import deploy_providers
from scf_api.services.deploy_gate import (
    AUTO_PROMOTE_ACTOR,
    GateReaders,
    audit_release,
    gate_readers,
)
from scf_api.services.deployment_service import DeploymentService
from scf_contracts.deployment import (
    DeploymentDTO,
    DeploymentRequest,
    DeploymentState,
)
from scf_db.factory_pause import autonomy_stopped
from scf_db.models import AgentRun, ChangeOutcome, RepositoryConnection, Task
from scf_db.models.deployment import Deployment, EnvironmentPipeline
from scf_db.models.factory_metrics import CHANGE_LANDED
from scf_db.risk_repository import DbRiskReader
from scf_deploy.errors import DeploymentConflictError
from scf_deploy.gate import (
    CIReader,
    CommitResolver,
    PolicyReader,
    SecurityReader,
    ValidationReader,
    resolve_commit,
)
from scf_deploy.health import HealthChecker
from scf_deploy.orchestrator import DeploymentOrchestrator
from scf_deploy.providers import DeployProvider
from scf_deploy.repository import DeploymentRepository
from scf_integrations.github import GitHubClient
from scf_worker.celery_app import celery_app
from scf_worker.run_workspace import _sandbox_commands

logger = logging.getLogger(__name__)

ProviderResolver = Callable[[dict], DeployProvider]
HealthResolver = Callable[[dict], HealthChecker]


RESUME_TASK = "scf.deployments.resume_waiting"

#: A deployment in one of these waits for its deploy, its health or its rollback.
WAITING_STATES = (
    DeploymentState.DEPLOYING,
    DeploymentState.VERIFYING,
    DeploymentState.CANARY,
    DeploymentState.ROLLING_BACK,
)


def _run_in_sandbox(workspace_id: uuid.UUID, command: str, timeout_s: int) -> int:
    """A health check's exit code, from an empty directory in the operator's sandbox."""
    root = SandboxSettings.from_env().worktree_root
    with tempfile.TemporaryDirectory(
        prefix="scf-health-", dir=root or None, ignore_cleanup_errors=True
    ) as holder:
        directory = Path(holder) / "tree"
        directory.mkdir()
        with _sandbox_commands(
            directory,
            None,
            run_id=uuid.uuid4(),
            workspace_id=workspace_id,
            settings=None,
            timeout_s=timeout_s,
        ) as (_, run_command):
            output = run_command(command)
    return 124 if output.timed_out else output.exit_code


def _orchestrator(
    session: Session,
    workspace_id: uuid.UUID,
    readers: GateReaders,
    *,
    provider_resolver: ProviderResolver | None,
    health_resolver: HealthResolver | None,
) -> DeploymentOrchestrator:
    return DeploymentOrchestrator(
        session,
        workspace_id=workspace_id,
        provider_resolver=provider_resolver or deploy_providers.provider_resolver(workspace_id),
        health_resolver=health_resolver
        or deploy_providers.health_resolver(partial(_run_in_sandbox, workspace_id)),
        policy=readers.policy,
        ci=readers.ci,
        validation=readers.validation,
        security=readers.security,
        risk=DbRiskReader(session),
        audit=partial(_audit, session),
        release=readers.release,
    )


def _audit(session: Session, action: str, dep: Deployment, metadata: dict[str, Any]) -> None:
    """A canary abort in the audit log, as the API's deployment service records it (#226)."""
    from scf_api.observability.audit_db import default_audit_log

    audit_release(session, action, dep, metadata)
    default_audit_log().record(
        category=AuditCategory.SYSTEM,
        action=action,
        actor="system",
        workspace_id=dep.workspace_id,
        target=f"deployment:{dep.id}",
        metadata=metadata,
    )


def request_deployment_sync(
    session_factory: sessionmaker[Session],
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    request: DeploymentRequest,
    initiated_by: str,
    policy: PolicyReader | None = None,
    ci: CIReader | None = None,
    validation: ValidationReader | None = None,
    security: SecurityReader | None = None,
    commits: CommitResolver | None = None,
    provider_resolver: ProviderResolver | None = None,
    health_resolver: HealthResolver | None = None,
) -> DeploymentDTO | None:
    """Create a deployment and drive it to a terminal/wait state.

    Returns ``None`` when no pipeline/environment matches the request; raises
    :class:`DeploymentConflictError` if the environment already has an active
    deployment, and :class:`GateBlockedError` when the named commit cannot be
    resolved and the repository enforces risk (#335).
    """
    readers = gate_readers(
        workspace_id,
        session_factory,
        policy=policy,
        ci=ci,
        validation=validation,
        security=security,
        commits=commits,
    )
    with session_factory() as session:
        repo = DeploymentRepository(session, workspace_id=workspace_id)
        pipeline = repo.get_pipeline_for_project(project_id)
        if pipeline is None:
            return None
        env = repo.get_environment(pipeline.id, request.environment)
        if env is None:
            return None
        if request.idempotency_key:
            existing = repo.find_by_idempotency(env.id, request.idempotency_key)
            if existing is not None:
                return DeploymentDTO.model_validate(existing)
        if repo.active_for_environment(env.id) is not None:
            raise DeploymentConflictError(f"an active deployment already exists for {env.name!r}")
        pred = repo.predecessor(env)
        commit_sha = resolve_commit(
            pipeline.repo_id,
            request.commit_sha,
            commits=readers.commits,
            policy=readers.policy,
        )
        dep = repo.create_deployment(
            project_id=project_id,
            pipeline_id=pipeline.id,
            environment_id=env.id,
            environment_name=env.name,
            repo_id=pipeline.repo_id,
            commit_sha=commit_sha,
            artifact_ref=request.artifact_ref,
            from_environment_name=pred.name if pred else None,
            kind=request.kind,
            trigger=request.trigger,
            initiated_by=initiated_by,
            workflow_run_id=request.workflow_run_id,
            agent_run_id=request.agent_run_id,
            idempotency_key=request.idempotency_key,
            state=DeploymentState.REQUESTED,
        )
        session.flush()
        dep_id = dep.id
        _orchestrator(
            session,
            workspace_id,
            readers,
            provider_resolver=provider_resolver,
            health_resolver=health_resolver,
        ).advance(dep_id)
        session.commit()
        return DeploymentDTO.model_validate(repo.get_or_404(dep_id))


def advance_deployment_sync(
    session_factory: sessionmaker[Session],
    *,
    workspace_id: uuid.UUID,
    deployment_id: uuid.UUID,
    policy: PolicyReader | None = None,
    ci: CIReader | None = None,
    validation: ValidationReader | None = None,
    security: SecurityReader | None = None,
    provider_resolver: ProviderResolver | None = None,
    health_resolver: HealthResolver | None = None,
) -> DeploymentState:
    """Resume driving a deployment (e.g. after a provider status callback)."""
    readers = gate_readers(
        workspace_id,
        session_factory,
        policy=policy,
        ci=ci,
        validation=validation,
        security=security,
    )
    with session_factory() as session:
        state = _orchestrator(
            session,
            workspace_id,
            readers,
            provider_resolver=provider_resolver,
            health_resolver=health_resolver,
        ).advance(deployment_id)
        session.commit()
        return state


def resume_waiting_sync(
    session_factory: sessionmaker[Session],
    *,
    provider_resolver: ProviderResolver | None = None,
    health_resolver: HealthResolver | None = None,
) -> int:
    """Advance every deployment that waits; returns how many were advanced (#612).

    One that another process is advancing is left to it, and one that fails does not
    stop the others: the next run tries it again.
    """
    waiting = Deployment.state.in_(WAITING_STATES)
    with session_factory() as session:
        found = session.execute(select(Deployment.id, Deployment.workspace_id).where(waiting)).all()
    advanced = 0
    for deployment_id, workspace_id in found:
        try:
            with session_factory() as session:
                held = session.scalar(
                    select(Deployment.id)
                    .where(Deployment.id == deployment_id, waiting)
                    .with_for_update(skip_locked=True)
                )
                if held is None:
                    continue
                _orchestrator(
                    session,
                    workspace_id,
                    gate_readers(workspace_id, session_factory),
                    provider_resolver=provider_resolver,
                    health_resolver=health_resolver,
                ).advance(deployment_id)
                session.commit()
                advanced += 1
        except Exception:
            logger.exception("could not advance deployment %s", deployment_id)
    return advanced


def _merged_commit(session: Session, pipeline: EnvironmentPipeline) -> str | None:
    """The newest change merged since the pipeline was saved, unless people took over (#623).

    They have once it is reverted, or once anyone else has deployed on this pipeline.
    ``None`` also while the factory is paused: it is promoted on resume.
    """
    repository = GitHubClient.owner_repo(pipeline.repo_id).lower()
    if autonomy_stopped(session, pipeline.workspace_id, [repository]):
        return None
    default_branch = session.scalar(
        select(RepositoryConnection.default_branch)
        .where(
            RepositoryConnection.workspace_id == pipeline.workspace_id,
            func.lower(RepositoryConnection.name) == repository,
            RepositoryConnection.is_active,
        )
        .limit(1)
    )
    landed = session.execute(
        select(ChangeOutcome, Task.repo_targets)
        .join(AgentRun, AgentRun.id == ChangeOutcome.agent_run_id)
        .join(Task, Task.id == AgentRun.task_id)
        .where(
            ChangeOutcome.workspace_id == pipeline.workspace_id,
            ChangeOutcome.outcome == CHANGE_LANDED,
            ChangeOutcome.outcome_at > pipeline.updated_at,
            func.lower(ChangeOutcome.repo_full_name) == repository,
        )
        .order_by(ChangeOutcome.outcome_at.desc())
    )
    for change, targets in landed:
        if not any(
            GitHubClient.owner_repo(target["repo"]).lower() == repository
            and target.get("base_branch", "main") == default_branch
            for target in targets
        ):
            continue
        taken_over = session.scalar(
            select(Deployment.id)
            .where(
                Deployment.pipeline_id == pipeline.id,
                Deployment.requested_at > change.outcome_at,
                Deployment.initiated_by != AUTO_PROMOTE_ACTOR,
            )
            .limit(1)
        )
        return None if change.reverted_at or taken_over else change.merge_commit_sha
    return None


def promote_merged_sync(
    session_factory: sessionmaker[Session], *, health_resolver: HealthResolver | None = None
) -> None:
    """Promote each pipeline's newest merged change as far as it opts in (#623).

    Every run asks again, so one that its CI, its last stage or another deployment held
    back goes on in a later run.
    """
    from scf_api.observability.audit_db import default_audit_log

    with session_factory() as session:
        pipelines = session.scalars(select(EnvironmentPipeline).where(EnvironmentPipeline.enabled))
        merged = [(p, sha) for p in pipelines if (sha := _merged_commit(session, p))]
    for pipeline, sha in merged:
        try:
            DeploymentService(
                session_factory=session_factory,
                audit=default_audit_log(),
                health_resolver=health_resolver,
            ).auto_promote_on_merge(
                ws=pipeline.workspace_id,
                project_id=pipeline.project_id,
                repo_id=pipeline.repo_id,
                commit_sha=sha,
            )
        except DeploymentConflictError:
            logger.info("%s waits for another deployment of %s", sha, pipeline.repo_id)
        except Exception:
            logger.exception("could not promote %s of %s", sha, pipeline.repo_id)


class CeleryDeploymentRequester:
    """``DeploymentRequester`` bound to a workspace; runs the create+advance now.

    Foundation note: the slice sketches a fire-and-forget Celery enqueue, but the
    ``DeploymentRequester`` Protocol returns a ``DeploymentDTO``. This concrete
    requester runs synchronously (so callers get the created deployment) and the
    long-running advance is the same deterministic loop the worker task uses.
    """

    def __init__(self, session_factory: sessionmaker[Session], *, workspace_id: uuid.UUID) -> None:
        self._sf = session_factory
        self._ws = workspace_id

    def request_promotion(
        self,
        *,
        project_id: uuid.UUID,
        request: DeploymentRequest,
        initiated_by: str,
    ) -> DeploymentDTO | None:
        return request_deployment_sync(
            self._sf,
            workspace_id=self._ws,
            project_id=project_id,
            request=request,
            initiated_by=initiated_by,
        )


def _session_factory() -> sessionmaker[Session]:  # pragma: no cover - prod seam
    from scf_db import create_db_engine, create_session_factory, get_database_url

    return create_session_factory(create_db_engine(get_database_url()))


@celery_app.task(name="scf.deployments.advance", queue="deployments")
def advance_deployment(
    deployment_id: str, workspace_id: str
) -> str:  # pragma: no cover - prod seam
    state = advance_deployment_sync(
        _session_factory(),
        workspace_id=uuid.UUID(workspace_id),
        deployment_id=uuid.UUID(deployment_id),
    )
    return state.value


# On the default queue: the shipped stacks run no worker for ``deployments``.
@celery_app.task(name=RESUME_TASK)
def resume_waiting() -> int:  # pragma: no cover - prod seam
    sessions = _session_factory()
    advanced = resume_waiting_sync(sessions)
    promote_merged_sync(sessions)
    return advanced


@celery_app.task(name="scf.deployments.request", queue="deployments")
def request_deployment_task(
    workspace_id: str,
    project_id: str,
    request: dict,
    initiated_by: str,
) -> str | None:  # pragma: no cover - prod seam
    dto = request_deployment_sync(
        _session_factory(),
        workspace_id=uuid.UUID(workspace_id),
        project_id=uuid.UUID(project_id),
        request=DeploymentRequest.model_validate(request),
        initiated_by=initiated_by,
    )
    return str(dto.id) if dto else None


__all__ = [
    "RESUME_TASK",
    "CeleryDeploymentRequester",
    "advance_deployment",
    "advance_deployment_sync",
    "promote_merged_sync",
    "request_deployment_sync",
    "request_deployment_task",
    "resume_waiting",
    "resume_waiting_sync",
]
