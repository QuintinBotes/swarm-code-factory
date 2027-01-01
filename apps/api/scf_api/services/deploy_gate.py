"""What a deployment's gate reads, for the API and the worker alike (#612).

A read that fails raises, and the gate refuses the deployment. Only development goes
without the policy of a repository that the workspace has no GitHub App for.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import yaml
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from scf_api.services.audit import SqlAuditWriter
from scf_api.services.automation_actions import standing_authorisation
from scf_api.services.pull_request_status import workspace_github_client
from scf_api.settings import get_settings
from scf_contracts import GatedChange, Policy, RiskClass, RiskRules
from scf_contracts.audit import AuditEvent
from scf_contracts.dtos import DeployRules
from scf_contracts.run_context import MERGE_GUARD_KEY
from scf_db.factory_pause import autonomy_stopped
from scf_db.models import (
    AgentRun,
    ApprovalRequest,
    ChangeOutcome,
    RunIntervention,
    WorkflowRun,
)
from scf_db.models.deployment import Deployment, Environment
from scf_db.models.enums import ApprovalGate
from scf_db.risk_repository import RiskRepository, ships_as
from scf_deploy.errors import GateBlockedError
from scf_deploy.gate import (
    CIReader,
    CommitResolver,
    PolicyReader,
    ReleaseReader,
    SecurityReader,
    ValidationReader,
)
from scf_deploy.schemas import GateConfig, HealthCheckSpec
from scf_integrations.code_hosts.github import check_runs_verdict
from scf_integrations.github import GitHubClient
from scf_obs.analytics.factory import FOREIGN_COMMIT
from scf_policy.loader import LEGACY_POLICY_RELATIVE_PATH, POLICY_RELATIVE_PATH

_FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


#: Who asks for a merged change's deployments (#623); any other one names its person.
AUTO_PROMOTE_ACTOR = "system:auto_promote"
#: The approval requests that authorise them, per repository, environment and risk class.
AUTO_DEPLOY_SUBJECT = "auto_deploy"


def standing_release(session: Session, dep: Deployment, env: Environment) -> dict[str, str] | None:
    """What deploys a merged change without an approval of its own (#623).

    A person's standing authorisation for its repository, environment and class, with that
    class. ``None`` when a person has to approve this deployment itself.
    """
    config = GateConfig.model_validate(env.gate_config or {})
    health = HealthCheckSpec.model_validate(env.health_check or {})
    # One person gave the authorisation, and only a health check can judge the canary.
    if dep.initiated_by != AUTO_PROMOTE_ACTOR or config.min_approvals > 1 or health.kind == "none":
        return None
    risks = RiskRepository(session)
    risk = risks.latest_for(GatedChange(workspace_id=dep.workspace_id, commit_sha=dep.commit_sha))
    if risk is not None and risk.workflow_run_id is not None:  # its last attempt is what merged
        [risk] = risks.list_classifications(
            dep.workspace_id, workflow_run_id=risk.workflow_run_id, limit=1
        )
    if risk is None or risk.fallback_applied or ships_as(risk) > RiskClass.LOW:
        return None
    merged = select(ChangeOutcome.agent_run_id).where(
        ChangeOutcome.workspace_id == dep.workspace_id,
        ChangeOutcome.merge_commit_sha == dep.commit_sha,
    )
    unclassified = select(RunIntervention.id).where(
        RunIntervention.agent_run_id.in_(merged), RunIntervention.kind == FOREIGN_COMMIT
    )
    if session.scalar(unclassified.limit(1)) is not None:
        return None
    repository = GitHubClient.owner_repo(dep.repo_id)
    if autonomy_stopped(session, dep.workspace_id, [repository]):
        return None
    authorisation = standing_authorisation(
        session,
        dep.workspace_id,
        repository,
        subject=AUTO_DEPLOY_SUBJECT,
        gate=ApprovalGate.DEPLOY,
        environment=env.name,
        risk_class=ships_as(risk).value,
    )
    given = session.get(ApprovalRequest, authorisation) if authorisation else None
    if given is None:
        return None
    named = config.approver_user_ids or config.approver_team_ids
    if named and given.decided_by_id not in config.approver_user_ids:
        return None
    return {
        "authorisation_id": str(given.id),
        "classification_id": str(risk.id),
        "risk_class": ships_as(risk).value,
    }


def audit_release(session: Session, action: str, dep: Deployment, metadata: dict[str, Any]) -> None:
    """Keep a step of a deployment released so in the workspace's audit log (#623)."""
    if "authorisation_id" not in metadata:
        return
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=dep.workspace_id,
            action=action,
            actor_type="system",
            target_type="deployment",
            target_id=dep.id,
            details={
                **metadata,
                "repository": dep.repo_id,
                "environment": dep.environment_name,
                "commit": dep.commit_sha,
            },
        )
    )


@dataclass(frozen=True)
class GateReaders:
    policy: PolicyReader
    ci: CIReader
    validation: ValidationReader
    commits: CommitResolver
    release: ReleaseReader = standing_release
    #: Nothing counts a commit's security findings yet, so ``security_clean`` is refused.
    security: SecurityReader | None = None


def gate_readers(
    workspace_id: uuid.UUID, sessions: Callable[[], Session], **instead: Any
) -> GateReaders:
    """The readers of a workspace's deployment gate, with any given ``instead`` of its own."""
    own = _RepositoryReader(workspace_id, sessions)
    readers = GateReaders(policy=own, ci=own, validation=own, commits=own)
    return replace(readers, **{name: r for name, r in instead.items() if r is not None})


class _NoGitHubAppError(Exception):
    def __init__(self) -> None:
        super().__init__("the workspace has no GitHub App for this repository")


class _RepositoryReader:
    """Reads a repository as the workspace's own App, and SCF's record of its commits."""

    def __init__(self, workspace_id: uuid.UUID, sessions: Callable[[], Session]) -> None:
        self._workspace_id = workspace_id
        self._sessions = sessions

    def deploy_rules(self, repo_id: str) -> DeployRules:
        policy = self._policy(repo_id)
        return policy.deploy_rules if policy is not None else DeployRules()

    def risk_rules(self, repo_id: str) -> RiskRules | None:
        policy = self._policy(repo_id)
        return policy.risk_rules if policy is not None else None

    def on_default_branch(self, repo_id: str, commit_sha: str) -> bool:
        try:
            with self._github(repo_id, {"contents": "read"}) as client:
                if not _FULL_SHA.fullmatch(commit_sha):  # it becomes part of the path
                    raise ValueError(f"{commit_sha!r} is not a commit's full hash")
                return client.on_default_branch(repo_id, commit_sha)
        except _NoGitHubAppError:
            if get_settings().environment == "development":  # as for the policy
                return True
            raise

    def commit_sha(self, repo: str, ref: str) -> str:
        with self._github(repo, {"contents": "read"}) as client:
            return client.commit_sha(repo, ref)

    def get_combined_status(self, repo_id: str, commit_sha: str) -> str:
        if not _FULL_SHA.fullmatch(commit_sha):  # it becomes part of the path that is read
            raise ValueError(f"{commit_sha!r} is not a commit's full hash")
        with self._github(repo_id, {"checks": "read"}) as client:
            green, reason, _ = check_runs_verdict(client.check_runs_for_ref(repo_id, commit_sha))
        return "success" if green else reason

    def validation_status(self, repo_id: str, commit_sha: str) -> str | None:
        """What the merge gate last recorded of the change this commit is, or that it merged."""
        merged = (
            select(AgentRun.workflow_run_id)
            .join(ChangeOutcome, ChangeOutcome.agent_run_id == AgentRun.id)
            .where(
                ChangeOutcome.workspace_id == self._workspace_id,
                ChangeOutcome.merge_commit_sha == commit_sha,
            )
        )
        head = WorkflowRun.context[(MERGE_GUARD_KEY, "head_commit")].as_string()
        with self._sessions() as session:
            contexts = session.scalars(
                select(WorkflowRun.context).where(
                    WorkflowRun.workspace_id == self._workspace_id,
                    or_(head == commit_sha, WorkflowRun.id.in_(merged)),
                )
            ).all()
        records = [c[MERGE_GUARD_KEY] for c in contexts if c.get(MERGE_GUARD_KEY)]
        newest = max(records, key=lambda r: str(r.get("read_at")), default=None)
        if newest is None or newest.get("spec_source") == "no_spec":
            return None
        return "pass" if newest.get("spec_validated") is True else "fail"

    def _policy(self, repo_id: str) -> Policy | None:
        """The policy on the repository's default branch; ``None`` when it has no such file.

        Raises:
            GateBlockedError: the policy could not be read.
        """
        why = f"the policy of {repo_id} could not be read"
        try:
            with self._github(repo_id, {"contents": "read"}) as client:
                for path in (POLICY_RELATIVE_PATH, LEGACY_POLICY_RELATIVE_PATH):
                    data = client.default_branch_file(repo_id, path.as_posix())
                    if data is not None:
                        break
        except Exception as exc:
            if isinstance(exc, _NoGitHubAppError) and get_settings().environment == "development":
                return None
            raise GateBlockedError([f"{why}: {exc}"]) from exc
        try:
            return None if data is None else Policy.model_validate(yaml.safe_load(data))
        except (ValueError, yaml.YAMLError):  # its message would quote the file
            raise GateBlockedError([f"{why}: it is not a valid policy"]) from None

    def _github(self, repo_id: str, permissions: dict[str, str]) -> GitHubClient:
        with self._sessions() as session:
            client = workspace_github_client(
                session,
                self._workspace_id,
                GitHubClient.owner_repo(repo_id),
                permissions=permissions,
            )
        if client is None:
            raise _NoGitHubAppError
        return client


__all__ = [
    "AUTO_DEPLOY_SUBJECT",
    "AUTO_PROMOTE_ACTOR",
    "GateReaders",
    "audit_release",
    "gate_readers",
    "standing_release",
]
