"""Deployment orchestration service (F31).

Owns pipeline upsert (validated against repo ``deploy_rules``), deployment
requests (idempotent, single-active-per-env), the approval decision path
(no-self-approval + distinct ``min_approvals``), cancel, rollback, and freeze
override. All work is workspace-scoped; cross-workspace ids surface as
``DeploymentNotFoundError`` (router -> 404).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from scf_api.deps import Principal
from scf_api.observability.audit import AuditCategory, AuditLog
from scf_api.services import deploy_providers
from scf_api.services.agent_dispatch import repo_connected
from scf_api.services.authz_service import AuthzService
from scf_api.services.deploy_gate import (
    AUTO_PROMOTE_ACTOR,
    GateReaders,
    audit_release,
    gate_readers,
)
from scf_api.settings import get_settings
from scf_contracts.deployment import (
    DeploymentDTO,
    DeploymentRequest,
    GateCheckName,
)
from scf_contracts.enums import UserRole
from scf_db.base import in_workspace
from scf_db.models import AgentRun, Project, Team, User, WorkflowRun
from scf_db.models.deployment import Deployment, Environment, EnvironmentPipeline
from scf_db.risk_repository import DbRiskReader
from scf_deploy.engine import DeploymentStateMachine
from scf_deploy.errors import (
    DeploymentConflictError,
    DeploymentNotFoundError,
    EnvironmentNotFoundError,
    InvalidTransitionError,
    PipelineNotFoundError,
    RuleValidationError,
    SelfApprovalError,
    UnauthorizedApproverError,
    VersionConflictError,
)
from scf_deploy.freeze import Clock, SystemClock
from scf_deploy.gate import (
    CIReader,
    CommitResolver,
    DeploymentGateEvaluator,
    PolicyReader,
    SecurityReader,
    ValidationReader,
    resolve_commit,
)
from scf_deploy.health import HealthChecker
from scf_deploy.orchestrator import DeploymentOrchestrator
from scf_deploy.pipeline import resolve_environments
from scf_deploy.providers import DeployProvider
from scf_deploy.repository import DeploymentRepository
from scf_deploy.schemas import (
    EnvironmentSpec,
    GateConfig,
    GateEvaluation,
    PipelineSpec,
    masked_provider_config,
)
from scf_deploy.states import (
    TERMINAL_STATES,
    DeploymentEvent,
    DeploymentEventType,
    DeploymentKind,
    DeploymentState,
    DeploymentTrigger,
)
from scf_integrations.github import GitHubClient


class NotInitiatorError(Exception):
    """Caller is neither the deployment initiator nor an admin."""


def authorize_approver(
    session: Session, dep: Deployment, env: Environment | None, principal: Principal
) -> None:
    """Raise unless ``principal`` may decide ``dep``."""
    actor = f"user:{principal.user_id}"
    agent_actor = f"agent:{principal.user_id}"
    if dep.initiated_by in {actor, agent_actor}:
        raise SelfApprovalError("the initiator cannot approve their own deployment")
    if principal.auth_method == "api_key" and not principal.decides:
        raise UnauthorizedApproverError("only a person decides a deployment")
    if env is not None:
        cfg = GateConfig.model_validate(env.gate_config or {})
        named = cfg.approver_user_ids or cfg.approver_team_ids
        if named and principal.user_id not in cfg.approver_user_ids:
            member = AuthzService(session).load_principal_context(
                dep.workspace_id, principal.user_id
            )
            if not any(t.team_id in cfg.approver_team_ids for t in member.team_memberships):
                raise UnauthorizedApproverError(
                    "principal is not in the environment approver group"
                )


class DeploymentService:
    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        audit: AuditLog | None = None,
        policy_reader: PolicyReader | None = None,
        ci_reader: CIReader | None = None,
        validation_reader: ValidationReader | None = None,
        security_reader: SecurityReader | None = None,
        commit_resolver: CommitResolver | None = None,
        provider_resolver: Callable[[dict], DeployProvider] | None = None,
        health_resolver: Callable[[dict], HealthChecker] | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._sf = session_factory
        self._audit = audit or AuditLog()
        self._policy = policy_reader
        self._ci = ci_reader
        self._validation = validation_reader
        self._security = security_reader
        self._commits = commit_resolver
        self._provider_resolver = provider_resolver
        self._health_resolver = health_resolver or deploy_providers.health_resolver()
        self._clock = clock or SystemClock()

    # ------------------------------------------------------------- helpers
    def _repo(self, session: Session, ws: uuid.UUID) -> DeploymentRepository:
        return DeploymentRepository(session, workspace_id=ws)

    def _engine(self, session: Session, ws: uuid.UUID) -> DeploymentStateMachine:
        return DeploymentStateMachine(session, workspace_id=ws)

    def _readers(self, ws: uuid.UUID) -> GateReaders:
        return gate_readers(
            ws,
            self._sf,
            policy=self._policy,
            ci=self._ci,
            validation=self._validation,
            security=self._security,
            commits=self._commits,
        )

    def _orchestrator(self, session: Session, ws: uuid.UUID) -> DeploymentOrchestrator:
        readers = self._readers(ws)

        def audit(action: str, dep: Deployment, metadata: dict[str, Any]) -> None:
            audit_release(session, action, dep, metadata)
            self._audit.record(
                category=AuditCategory.SYSTEM,
                action=action,
                actor="system",
                workspace_id=ws,
                target=f"deployment:{dep.id}",
                metadata=metadata,
            )

        return DeploymentOrchestrator(
            session,
            workspace_id=ws,
            engine=self._engine(session, ws),
            provider_resolver=self._provider_resolver or deploy_providers.provider_resolver(ws),
            health_resolver=self._health_resolver,
            policy=readers.policy,
            ci=readers.ci,
            validation=readers.validation,
            security=readers.security,
            clock=self._clock,
            risk=DbRiskReader(session),
            audit=audit,
            release=readers.release,
        )

    @staticmethod
    def _dto(dep: Deployment) -> DeploymentDTO:
        return DeploymentDTO.model_validate(dep)

    def _audit_record(self, action: str, *, ws: uuid.UUID, actor: str, target: str) -> None:
        self._audit.record(
            category=AuditCategory.SYSTEM,
            action=action,
            actor=actor,
            workspace_id=ws,
            target=target,
        )

    # ------------------------------------------------------------ pipeline
    def get_pipeline(self, *, ws: uuid.UUID, project_id: uuid.UUID) -> dict:
        with self._sf() as session:
            repo = self._repo(session, ws)
            pipeline = repo.get_pipeline_for_project(project_id)
            if pipeline is None:
                raise PipelineNotFoundError(str(project_id))
            return self._pipeline_view(repo, pipeline)

    def upsert_pipeline(
        self,
        *,
        ws: uuid.UUID,
        project_id: uuid.UUID,
        repo_id: str,
        enabled: bool,
        version: int,
        environments: list,
        actor: str,
    ) -> dict:
        if any(GateCheckName.SECURITY_CLEAN in e.gate_config.required_checks for e in environments):
            raise RuleValidationError("security_clean has no source yet")
        rules = self._readers(ws).policy.deploy_rules(repo_id)
        requested_restricted = {
            e.name: e.is_restricted for e in environments if e.is_restricted is not None
        }
        spec = PipelineSpec(
            repo_id=repo_id,
            enabled=enabled,
            environments=[
                EnvironmentSpec(
                    name=e.name,
                    rank=e.rank,
                    requires_approval=e.requires_approval,
                    gate_config=e.gate_config,
                    provider_config=e.provider_config,
                    health_check=e.health_check,
                )
                for e in environments
            ],
        )
        resolved = resolve_environments(spec, rules, requested_restricted=requested_restricted)

        with self._sf() as session:
            project = session.get(Project, project_id)
            if project is None or project.workspace_id != ws:
                raise PipelineNotFoundError(str(project_id))
            for env in environments:
                approvers = [(User, i) for i in env.gate_config.approver_user_ids] + [
                    (Team, i) for i in env.gate_config.approver_team_ids
                ]
                for model, ident in approvers:
                    if in_workspace(session, model, ident, ws) is None:
                        raise PipelineNotFoundError(f"approver {ident} not found")
            repo = self._repo(session, ws)
            existing = repo.get_pipeline_for_project(project_id)
            # Development may have no GitHub App, and so no repository it could connect.
            if (
                (existing is None or existing.repo_id != repo_id)
                and get_settings().environment != "development"
                and not repo_connected(session, ws, GitHubClient.owner_repo(repo_id))
            ):
                raise RuleValidationError(
                    f"{repo_id} is not connected to this workspace; "
                    "connect it with POST /integration/repositories"
                )
            if existing is None:
                existing = EnvironmentPipeline(
                    workspace_id=ws,
                    project_id=project_id,
                    repo_id=repo_id,
                    enabled=enabled,
                    version=1,
                )
                session.add(existing)
                session.flush()
            else:
                if existing.version != version:
                    raise VersionConflictError(existing.version)
                existing.repo_id = repo_id
                existing.enabled = enabled
                existing.version += 1
            self._sync_environments(session, ws, existing, resolved)
            session.commit()
            self._audit_record(
                "deployment.pipeline.upsert",
                ws=ws,
                actor=actor,
                target=f"pipeline:{existing.id}",
            )
            repo = self._repo(session, ws)
            pipeline = repo.get_pipeline_for_project(project_id)
            if pipeline is None:  # pragma: no cover - just upserted above
                raise PipelineNotFoundError(str(project_id))
            return self._pipeline_view(repo, pipeline)

    def _sync_environments(
        self,
        session: Session,
        ws: uuid.UUID,
        pipeline: EnvironmentPipeline,
        resolved: list,
    ) -> None:
        existing = {e.name: e for e in pipeline.environments}
        # Offset existing ranks to avoid transient unique(rank) collisions.
        for existing_env in existing.values():
            existing_env.rank += 1000
        session.flush()
        seen: set[str] = set()
        for r in resolved:
            seen.add(r.name)
            env = existing.get(r.name)
            if env is None:
                env = Environment(workspace_id=ws, pipeline_id=pipeline.id, name=r.name)
                session.add(env)
            env.rank = r.rank
            env.is_restricted = r.is_restricted
            env.requires_approval = r.requires_approval
            env.gate_config = r.gate_config
            env.provider_config = r.provider_config
            env.health_check = r.health_check
        for name, env in existing.items():
            if name not in seen:
                session.delete(env)
        session.flush()

    def _pipeline_view(self, repo: DeploymentRepository, pipeline: EnvironmentPipeline) -> dict:
        envs = []
        for env in repo.environments(pipeline.id):
            current = repo.currently_deployed(env.id)
            envs.append(
                {
                    "id": env.id,
                    "name": env.name,
                    "rank": env.rank,
                    "is_restricted": env.is_restricted,
                    "requires_approval": env.requires_approval,
                    "gate_config": env.gate_config,
                    "provider_config": masked_provider_config(env.provider_config),
                    "health_check": env.health_check,
                    "currently_deployed": self._dto(current) if current else None,
                }
            )
        return {
            "id": pipeline.id,
            "project_id": pipeline.project_id,
            "repo_id": pipeline.repo_id,
            "enabled": pipeline.enabled,
            "version": pipeline.version,
            "environments": envs,
        }

    # ---------------------------------------------------------- deployments
    def request_deployment(
        self,
        *,
        ws: uuid.UUID,
        project_id: uuid.UUID,
        request: DeploymentRequest,
        initiated_by: str,
    ) -> DeploymentDTO:
        with self._sf() as session:
            for model, run_id in (
                (AgentRun, request.agent_run_id),
                (WorkflowRun, request.workflow_run_id),
            ):
                if run_id is not None and in_workspace(session, model, run_id, ws) is None:
                    raise DeploymentNotFoundError(f"no run {run_id}")
            repo = self._repo(session, ws)
            pipeline = repo.get_pipeline_for_project(project_id)
            if pipeline is None:
                raise PipelineNotFoundError(str(project_id))
            env = repo.get_environment(pipeline.id, request.environment)
            if env is None:
                raise EnvironmentNotFoundError(request.environment)
            if request.idempotency_key:
                existing = repo.find_by_idempotency(env.id, request.idempotency_key)
                if existing is not None:
                    return self._dto(existing)
            if repo.active_for_environment(env.id) is not None:
                raise DeploymentConflictError(
                    f"an active deployment already exists for {env.name!r}"
                )
            pred = repo.predecessor(env)
            readers = self._readers(ws)
            commit_sha = resolve_commit(
                pipeline.repo_id,
                request.commit_sha,
                commits=readers.commits,
                policy=readers.policy,
            )
            try:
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
            except IntegrityError as exc:
                session.rollback()
                raise DeploymentConflictError(str(exc)) from exc
            dep_id = dep.id
            self._orchestrator(session, ws).advance(dep_id)
            session.commit()
            self._audit_record(
                "deployment.request",
                ws=ws,
                actor=initiated_by,
                target=f"deployment:{dep_id}",
            )
            return self._dto(self._repo(session, ws).get_or_404(dep_id))

    def request_promotion(
        self,
        *,
        ws: uuid.UUID,
        project_id: uuid.UUID,
        request: DeploymentRequest,
        initiated_by: str,
    ) -> DeploymentDTO:
        """``DeploymentRequester`` entrypoint (board/automation/merge handlers)."""
        return self.request_deployment(
            ws=ws,
            project_id=project_id,
            request=request,
            initiated_by=initiated_by,
        )

    def auto_promote_on_merge(
        self,
        *,
        ws: uuid.UUID,
        project_id: uuid.UUID,
        repo_id: str,
        commit_sha: str,
    ) -> DeploymentDTO | None:
        """Promote a merged commit through the stages that opt in, from the first (AC21, #623).

        Stops at a stage that has ``auto_promote_on_merge`` disabled, and after one the
        commit is not live on yet: ask again to go on from there. Returns the last
        stage's deployment, or ``None`` when there is none. Idempotent on
        ``{env}:{commit_sha}``.
        """
        with self._sf() as session:
            repo = self._repo(session, ws)
            pipeline = repo.get_pipeline_for_project(project_id)
            if pipeline is None or not pipeline.enabled or pipeline.repo_id != repo_id:
                return None
            environments = repo.environments(pipeline.id)
        promoted: DeploymentDTO | None = None
        for env in environments:
            cfg = GateConfig.model_validate(env.gate_config or {})
            if not cfg.auto_promote_on_merge:
                break
            key = f"{env.name}:{commit_sha}"
            with self._sf() as session:
                asked = self._repo(session, ws).find_by_idempotency(env.id, key) is not None
            # The gate would reject a commit whose CI still runs, for good.
            if not asked and GateCheckName.CI_GREEN in cfg.required_checks:
                ci = self._readers(ws).ci.get_combined_status(repo_id, commit_sha) or ""
                if ci.startswith(("ci_pending", "ci_no_check_runs")):
                    break
            promoted = self.request_deployment(
                ws=ws,
                project_id=project_id,
                request=DeploymentRequest(
                    environment=env.name,
                    commit_sha=commit_sha,
                    trigger=DeploymentTrigger.AUTO_PROMOTE,
                    idempotency_key=key,
                ),
                initiated_by=AUTO_PROMOTE_ACTOR,
            )
            with self._sf() as session:
                live = self._repo(session, ws).currently_deployed(env.id)
            if live is None or live.id != promoted.id:
                break
        return promoted

    def list_deployments(
        self,
        *,
        ws: uuid.UUID,
        project_id: uuid.UUID,
        environment: str | None = None,
        state: DeploymentState | None = None,
        limit: int = 50,
    ) -> list[DeploymentDTO]:
        with self._sf() as session:
            repo = self._repo(session, ws)
            rows = repo.list_deployments(
                project_id=project_id,
                environment_name=environment,
                state=state,
                limit=limit,
            )
            return [self._dto(r) for r in rows]

    def get_deployment(self, *, ws: uuid.UUID, deployment_id: uuid.UUID) -> dict:
        with self._sf() as session:
            repo = self._repo(session, ws)
            dep = repo.get_or_404(deployment_id)
            checks = repo.checks(deployment_id)
            transitions = repo.transitions(deployment_id)
            detail = self._dto(dep).model_dump()
            detail["checks"] = [
                {
                    "name": c.name,
                    "status": c.status,
                    "detail": c.detail,
                    "metrics": c.metrics,
                }
                for c in checks
            ]
            detail["transitions"] = [
                {
                    "sequence": t.sequence,
                    "from_state": t.from_state,
                    "to_state": t.to_state,
                    "event": t.event,
                    "actor": t.actor,
                    "created_at": t.created_at,
                }
                for t in transitions
            ]
            detail["gate"] = None
            detail["diff_since"] = None
            return detail

    def get_rollout(self, *, ws: uuid.UUID, deployment_id: uuid.UUID) -> dict:
        """The deployment's live rollout (#226); a direct promotion has no evaluations."""
        with self._sf() as session:
            dep = self._repo(session, ws).get_or_404(deployment_id)
            rollout = dep.rollout or {}
            return {
                "deployment_id": dep.id,
                "strategy": rollout.get("strategy", "direct"),
                "stage": dep.state,
                "started_at": rollout.get("started_at"),
                "evaluations": rollout.get("evaluations", []),
                "decision": rollout.get("decision"),
                "breach": rollout.get("breach"),
            }

    def get_gate(self, *, ws: uuid.UUID, deployment_id: uuid.UUID) -> GateEvaluation:
        with self._sf() as session:
            repo = self._repo(session, ws)
            repo.get_or_404(deployment_id)
            readers = self._readers(ws)
            evaluator = DeploymentGateEvaluator(
                repo,
                policy=readers.policy,
                ci=readers.ci,
                validation=readers.validation,
                security=readers.security,
                clock=self._clock,
                # A preview decides nothing, so it shows the risk without recording it.
                risk=DbRiskReader(session, record=False),
                release=readers.release,
            )
            return evaluator.evaluate(deployment_id, persist=False)

    # ------------------------------------------------------------- decision
    def decide(
        self,
        *,
        ws: uuid.UUID,
        deployment_id: uuid.UUID,
        decision: str,
        principal: Principal,
        note: str | None = None,
    ) -> DeploymentDTO:
        with self._sf() as session:
            repo = self._repo(session, ws)
            dep = repo.get_or_404(deployment_id)
            if dep.state != DeploymentState.AWAITING_APPROVAL:
                raise InvalidTransitionError(
                    f"deployment is not awaiting approval (state={dep.state.value})"
                )
            env = session.get(Environment, dep.environment_id)
            authorize_approver(session, dep, env, principal)
            actor = f"user:{principal.user_id}"
            engine = self._engine(session, ws)
            if decision == "reject":
                engine.transition(
                    deployment_id,
                    DeploymentEvent(type=DeploymentEventType.REJECT, actor=actor),
                )
            elif decision == "approve":
                try:
                    repo.add_approval(
                        deployment_id,
                        approver_user_id=principal.user_id,
                        decision="approve",
                        reason=note,
                    )
                    session.flush()
                except IntegrityError:
                    session.rollback()
                    dep = repo.get_or_404(deployment_id)
                cfg = GateConfig.model_validate((env.gate_config if env else {}) or {})
                if repo.distinct_approver_count(deployment_id) >= max(1, cfg.min_approvals):
                    engine.transition(
                        deployment_id,
                        DeploymentEvent(type=DeploymentEventType.APPROVE, actor=actor),
                    )
                    self._orchestrator(session, ws).advance(deployment_id)
            else:
                raise InvalidTransitionError(f"unknown decision {decision!r}")
            session.commit()
            self._audit.record(
                category=AuditCategory.APPROVAL,
                action=f"deployment.{decision}",
                actor=actor,
                workspace_id=ws,
                target=f"deployment:{deployment_id}",
            )
            return self._dto(self._repo(session, ws).get_or_404(deployment_id))

    # --------------------------------------------------------------- cancel
    def cancel(
        self, *, ws: uuid.UUID, deployment_id: uuid.UUID, principal: Principal
    ) -> DeploymentDTO:
        with self._sf() as session:
            repo = self._repo(session, ws)
            dep = repo.get_or_404(deployment_id)
            if dep.state in TERMINAL_STATES:
                raise InvalidTransitionError("deployment is already terminal")
            actor = f"user:{principal.user_id}"
            if dep.initiated_by != actor and principal.role != UserRole.ADMIN:
                raise NotInitiatorError("only the initiator or an admin can cancel a deployment")
            self._engine(session, ws).transition(
                deployment_id,
                DeploymentEvent(type=DeploymentEventType.CANCEL, actor=actor),
            )
            session.commit()
            self._audit_record(
                "deployment.cancel",
                ws=ws,
                actor=actor,
                target=f"deployment:{deployment_id}",
            )
            return self._dto(self._repo(session, ws).get_or_404(deployment_id))

    # ------------------------------------------------------------- rollback
    def rollback(
        self, *, ws: uuid.UUID, deployment_id: uuid.UUID, principal: Principal
    ) -> DeploymentDTO:
        with self._sf() as session:
            repo = self._repo(session, ws)
            dep = repo.get_or_404(deployment_id)
            orchestrator = self._orchestrator(session, ws)
            rb = orchestrator.start_rollback(dep, initiated_by=f"user:{principal.user_id}")
            if rb is None:
                raise InvalidTransitionError("no last-good artifact to roll back to")
            rb_id = rb.id
            orchestrator.advance(rb_id)
            session.commit()
            self._audit_record(
                "deployment.rollback",
                ws=ws,
                actor=f"user:{principal.user_id}",
                target=f"deployment:{rb_id}",
            )
            return self._dto(self._repo(session, ws).get_or_404(rb_id))

    # ------------------------------------------------------- freeze override
    def override_freeze(
        self,
        *,
        ws: uuid.UUID,
        deployment_id: uuid.UUID,
        principal: Principal,
        reason: str,
    ) -> DeploymentDTO:
        with self._sf() as session:
            repo = self._repo(session, ws)
            dep = repo.get_or_404(deployment_id)
            env = session.get(Environment, dep.environment_id)
            if env is None:
                raise EnvironmentNotFoundError(dep.environment_name)
            if repo.active_for_environment(env.id) is not None:
                raise DeploymentConflictError(
                    f"an active deployment already exists for {env.name!r}"
                )
            new = repo.create_deployment(
                project_id=dep.project_id,
                pipeline_id=dep.pipeline_id,
                environment_id=dep.environment_id,
                environment_name=dep.environment_name,
                repo_id=dep.repo_id,
                commit_sha=dep.commit_sha,
                # The same change: its gate reads the same risk class (#194).
                workflow_run_id=dep.workflow_run_id,
                agent_run_id=dep.agent_run_id,
                artifact_ref=dep.artifact_ref,
                from_environment_name=dep.from_environment_name,
                kind=DeploymentKind.PROMOTION,
                trigger=dep.trigger,
                initiated_by=f"user:{principal.user_id}",
                freeze_override_by=principal.user_id,
                state=DeploymentState.REQUESTED,
            )
            session.flush()
            new_id = new.id
            repo.append_transition(
                new,
                from_state=DeploymentState.REQUESTED.value,
                to_state=DeploymentState.REQUESTED.value,
                event="freeze_override",
                actor=f"user:{principal.user_id}",
                payload={"reason": reason, "overrides": str(deployment_id)},
            )
            self._orchestrator(session, ws).advance(new_id)
            session.commit()
            self._audit_record(
                "deployment.freeze_override",
                ws=ws,
                actor=f"user:{principal.user_id}",
                target=f"deployment:{new_id}",
            )
            return self._dto(self._repo(session, ws).get_or_404(new_id))


__all__ = ["DeploymentService", "NotInitiatorError"]
