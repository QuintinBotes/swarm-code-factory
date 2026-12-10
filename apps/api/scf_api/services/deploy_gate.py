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

from scf_api.services.pull_request_status import workspace_github_client
from scf_api.settings import get_settings
from scf_contracts import Policy, RiskRules
from scf_contracts.dtos import DeployRules
from scf_contracts.run_context import MERGE_GUARD_KEY
from scf_db.models import AgentRun, ChangeOutcome, WorkflowRun
from scf_deploy.errors import GateBlockedError
from scf_deploy.gate import (
    CIReader,
    CommitResolver,
    PolicyReader,
    SecurityReader,
    ValidationReader,
)
from scf_integrations.code_hosts.github import check_runs_verdict
from scf_integrations.github import GitHubClient
from scf_policy.loader import LEGACY_POLICY_RELATIVE_PATH, POLICY_RELATIVE_PATH

_FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


@dataclass(frozen=True)
class GateReaders:
    policy: PolicyReader
    ci: CIReader
    validation: ValidationReader
    commits: CommitResolver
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

    def commit_sha(self, repo: str, ref: str) -> str:
        with self._github(repo, "contents") as client:
            return client.commit_sha(repo, ref)

    def get_combined_status(self, repo_id: str, commit_sha: str) -> str:
        if not _FULL_SHA.fullmatch(commit_sha):  # it becomes part of the path that is read
            raise ValueError(f"{commit_sha!r} is not a commit's full hash")
        with self._github(repo_id, "checks") as client:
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
            with self._github(repo_id, "contents") as client:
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

    def _github(self, repo_id: str, permission: str) -> GitHubClient:
        with self._sessions() as session:
            client = workspace_github_client(
                session,
                self._workspace_id,
                GitHubClient.owner_repo(repo_id),
                permissions={permission: "read"},
            )
        if client is None:
            raise _NoGitHubAppError
        return client


__all__ = ["GateReaders", "gate_readers"]
