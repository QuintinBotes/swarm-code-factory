"""The deployment gate evaluator — the deploy analogue of F08's MergeGateEvaluator.

Composes repo policy ``deploy_rules``, predecessor-success ordering, automated
checks (CI green, spec validated, security clean), and freeze-window state into a
:class:`GateEvaluation`. **Deterministic, total, and never raises** — every input
combination yields a ``GateEvaluation``. Restricted environments **always**
require human approval; no input can relax that. A classified change's risk class
may gate a deploy too, when its repository enforces risk (#194); it never ungates one.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Protocol, runtime_checkable

from scf_contracts import (
    ClassifiedChange,
    GatedChange,
    RiskGate,
    RiskReader,
    RiskRules,
    gate_decision,
    tighten_deploy,
)
from scf_contracts.dtos import DeployRules
from scf_db.factory_pause import autonomy_stopped
from scf_db.models.deployment import Environment
from scf_deploy.errors import GateBlockedError
from scf_deploy.freeze import Clock, SystemClock, is_frozen
from scf_deploy.repository import DeploymentRepository
from scf_deploy.schemas import (
    FreezeWindow,
    GateCheckResult,
    GateConfig,
    GateEvaluation,
)
from scf_deploy.states import (
    DeploymentTrigger,
    GateCheckName,
    GateCheckStatus,
)

logger = logging.getLogger(__name__)

#: A full commit hash, as git and the repository host write one.
_FULL_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


@runtime_checkable
class PolicyReader(Protocol):
    def deploy_rules(self, repo_id: str) -> DeployRules: ...

    def risk_rules(self, repo_id: str) -> RiskRules | None: ...


@runtime_checkable
class CommitResolver(Protocol):
    """The repository host's full hash of the commit a ref names (#335)."""

    def commit_sha(self, repo: str, ref: str) -> str: ...


@runtime_checkable
class CIReader(Protocol):
    """F08's ``GitHubAdapter.get_combined_status`` consumer view."""

    def get_combined_status(self, repo_id: str, commit_sha: str) -> str | None: ...


@runtime_checkable
class ValidationReader(Protocol):
    """F02 ValidationReport reader, pinned to ``head_sha == commit_sha``."""

    def validation_status(self, repo_id: str, commit_sha: str) -> str | None: ...


@runtime_checkable
class SecurityReader(Protocol):
    def critical_findings(self, repo_id: str, commit_sha: str) -> int | None: ...


class _SeenRisk:
    """A risk reader that keeps the classification it found, so one lookup decides both
    the deploy gate and the rollout strategy."""

    def __init__(self, inner: RiskReader) -> None:
        self._inner = inner
        self.found: ClassifiedChange | None = None

    def risk_for(self, change: GatedChange) -> ClassifiedChange | None:
        self.found = self._inner.risk_for(change)
        return self.found

    def observe(
        self, risk: ClassifiedChange, *, gate: RiskGate, actual: str, risk_decision: str
    ) -> None:
        self._inner.observe(risk, gate=gate, actual=actual, risk_decision=risk_decision)


class _NullPolicyReader:
    def deploy_rules(self, repo_id: str) -> DeployRules:
        return DeployRules()

    def risk_rules(self, repo_id: str) -> RiskRules | None:
        return None


class _NullCIReader:
    def get_combined_status(self, repo_id: str, commit_sha: str) -> str | None:
        return None


class _NullValidationReader:
    def validation_status(self, repo_id: str, commit_sha: str) -> str | None:
        return None


class _NullSecurityReader:
    def critical_findings(self, repo_id: str, commit_sha: str) -> int | None:
        return None


def resolve_commit(
    repo_id: str, ref: str, *, commits: CommitResolver | None, policy: PolicyReader | None
) -> str:
    """The full hash of the commit a deploy names, so its gate finds the change's risk (#335).

    A full hash is kept; a branch name or an abbreviated hash is asked of the
    repository host. One the host cannot resolve is kept as named, and the gate
    decides as for an unclassified change, unless the repository enforces risk.

    Raises:
        GateBlockedError: the ref is unresolved and the repository enforces risk.
    """
    if _FULL_SHA.fullmatch(ref):
        return ref
    try:
        sha = commits.commit_sha(repo_id, ref) if commits is not None else None
    except Exception:
        logger.warning("could not resolve %r in %s to a commit", ref, repo_id, exc_info=True)
        sha = None
    if sha and _FULL_SHA.fullmatch(sha):
        return sha
    rules = policy.risk_rules(repo_id) if policy is not None else None
    if rules is not None and rules.enforcement == "enforcing":
        raise GateBlockedError(
            [f"commit {ref!r} could not be resolved to a full hash, so its risk is unknown"]
        )
    return ref


#: Deployments no person asked for.
_POLICY_TRIGGERS = (
    DeploymentTrigger.AUTO_PROMOTE,
    DeploymentTrigger.AGENT,
    DeploymentTrigger.AUTOMATION,
)


class DeploymentGateEvaluator:
    def __init__(
        self,
        repo: DeploymentRepository,
        *,
        policy: PolicyReader | None = None,
        ci: CIReader | None = None,
        validation: ValidationReader | None = None,
        security: SecurityReader | None = None,
        clock: Clock | None = None,
        risk: RiskReader | None = None,
    ) -> None:
        self.repo = repo
        self.risk = risk
        self.policy = policy or _NullPolicyReader()
        self.ci = ci or _NullCIReader()
        self.validation = validation or _NullValidationReader()
        self.security = security or _NullSecurityReader()
        self.clock = clock or SystemClock()

    def evaluate(self, deployment_id: uuid.UUID, *, persist: bool = False) -> GateEvaluation:
        dep = self.repo.get_or_404(deployment_id)
        env = self.repo.session.get(Environment, dep.environment_id)
        if env is None:  # pragma: no cover - referential integrity guarantees it
            raise ValueError("deployment has no environment")
        gate_config = GateConfig.model_validate(env.gate_config or {})
        required = set(gate_config.required_checks)
        rules = self._safe_deploy_rules(dep.repo_id)

        checks: list[GateCheckResult] = []
        checks.append(self._check_policy(env.name, rules))
        checks.append(self._check_predecessor(env, dep.commit_sha))
        if GateCheckName.CI_GREEN in required:
            checks.append(self._check_ci(dep.repo_id, dep.commit_sha))
        if GateCheckName.SPEC_VALIDATED in required:
            checks.append(self._check_spec(dep.repo_id, dep.commit_sha))
        if GateCheckName.SECURITY_CLEAN in required:
            checks.append(self._check_security(dep.repo_id, dep.commit_sha))
        checks.append(
            self._check_freeze(gate_config, frozen_overridden=dep.freeze_override_by is not None)
        )

        agent_blocked = dep.trigger == DeploymentTrigger.AGENT and not rules.allow_agent_deploy
        # #610: what no person asked for waits for one while the factory is stopped; a
        # rollback never does.
        policy_released = dep.trigger in _POLICY_TRIGGERS and autonomy_stopped(
            self.repo.session, dep.workspace_id, [dep.repo_id]
        )
        requires_human_approval = bool(
            env.is_restricted or env.requires_approval or agent_blocked or policy_released
        )
        change = GatedChange(
            workspace_id=dep.workspace_id,
            commit_sha=dep.commit_sha,
            agent_run_id=dep.agent_run_id,
            workflow_run_id=dep.workflow_run_id,
        )
        risk = _SeenRisk(self.risk) if self.risk is not None else None
        mode = gate_decision(
            risk,
            change,
            "deploy",
            "gated" if requires_human_approval else "auto",
            lambda own, req: tighten_deploy(own, req.deploy_mode),
        )
        requires_human_approval = mode == "gated"
        found = risk.found if risk is not None else None
        # An enforced class that requires a gated rollout deploys as a canary (#226).
        canary = (
            found is not None
            and found.enforcement == "enforcing"
            and found.requirements.deploy_mode == "gated"
        )
        can_proceed = all(c.status != GateCheckStatus.FAILED for c in checks)
        blocking = [c.detail for c in checks if c.status == GateCheckStatus.FAILED]

        if persist:
            for c in checks:
                self.repo.add_check_result(
                    deployment_id,
                    name=c.name,
                    status=c.status,
                    detail=c.detail,
                    metrics=c.metrics,
                )

        return GateEvaluation(
            deployment_id=deployment_id,
            environment=env.name,
            can_proceed=can_proceed,
            requires_human_approval=requires_human_approval,
            checks=checks,
            blocking_reasons=blocking,
            rollout_strategy="canary" if canary else "direct",
        )

    # ----------------------------------------------------------- check impls
    def _safe_deploy_rules(self, repo_id: str) -> DeployRules:
        try:
            return self.policy.deploy_rules(repo_id)
        except Exception:
            return DeployRules()

    def _check_policy(self, env_name: str, rules: DeployRules) -> GateCheckResult:
        known = {e.lower() for e in rules.environments} | {
            e.lower() for e in rules.restricted_environments
        }
        if known and env_name.lower() not in known:
            return GateCheckResult(
                name=GateCheckName.POLICY_ALLOWS,
                status=GateCheckStatus.FAILED,
                detail=f"environment {env_name!r} is not declared in deploy_rules",
            )
        return GateCheckResult(
            name=GateCheckName.POLICY_ALLOWS,
            status=GateCheckStatus.PASSED,
            detail=f"environment {env_name!r} permitted by deploy_rules",
        )

    def _check_predecessor(self, env: Environment, commit_sha: str) -> GateCheckResult:
        if env.rank == 0:
            return GateCheckResult(
                name=GateCheckName.PREDECESSOR_SUCCEEDED,
                status=GateCheckStatus.SKIPPED,
                detail="first stage has no predecessor",
            )
        pred = self.repo.predecessor(env)
        match = self.repo.predecessor_succeeded_for(env, commit_sha)
        if match is not None:
            return GateCheckResult(
                name=GateCheckName.PREDECESSOR_SUCCEEDED,
                status=GateCheckStatus.PASSED,
                detail=f"{pred.name if pred else 'predecessor'} succeeded for {commit_sha}",
            )
        current = self.repo.currently_deployed(pred.id) if pred else None
        on = current.commit_sha if current else "nothing"
        return GateCheckResult(
            name=GateCheckName.PREDECESSOR_SUCCEEDED,
            status=GateCheckStatus.FAILED,
            detail=(
                f"{env.name} requires {pred.name if pred else 'predecessor'} to have a "
                f"successful deployment of {commit_sha}; it is on {on}"
            ),
        )

    def _check_ci(self, repo_id: str, commit_sha: str) -> GateCheckResult:
        try:
            status = self.ci.get_combined_status(repo_id, commit_sha)
        except Exception:
            status = None
        if status == "success":
            return GateCheckResult(
                name=GateCheckName.CI_GREEN,
                status=GateCheckStatus.PASSED,
                detail="CI combined status is success",
                metrics={"ci_status": "success"},
            )
        return GateCheckResult(
            name=GateCheckName.CI_GREEN,
            status=GateCheckStatus.FAILED,
            detail=f"CI combined status is {status or 'unknown'} (want success)",
            metrics={"ci_status": str(status)},
        )

    def _check_spec(self, repo_id: str, commit_sha: str) -> GateCheckResult:
        try:
            status = self.validation.validation_status(repo_id, commit_sha)
        except Exception:
            status = None
        if status is None:
            return GateCheckResult(
                name=GateCheckName.SPEC_VALIDATED,
                status=GateCheckStatus.SKIPPED,
                detail="no validation report linked to this commit",
            )
        if status == "pass":
            return GateCheckResult(
                name=GateCheckName.SPEC_VALIDATED,
                status=GateCheckStatus.PASSED,
                detail="validation report passed for this commit",
            )
        return GateCheckResult(
            name=GateCheckName.SPEC_VALIDATED,
            status=GateCheckStatus.FAILED,
            detail=f"validation report status is {status!r} (want pass)",
        )

    def _check_security(self, repo_id: str, commit_sha: str) -> GateCheckResult:
        try:
            findings = self.security.critical_findings(repo_id, commit_sha)
        except Exception:
            findings = None
        if findings is None:
            return GateCheckResult(
                name=GateCheckName.SECURITY_CLEAN,
                status=GateCheckStatus.SKIPPED,
                detail="no security-review report available",
            )
        if findings == 0:
            return GateCheckResult(
                name=GateCheckName.SECURITY_CLEAN,
                status=GateCheckStatus.PASSED,
                detail="no critical security findings",
            )
        return GateCheckResult(
            name=GateCheckName.SECURITY_CLEAN,
            status=GateCheckStatus.FAILED,
            detail=f"{findings} critical security finding(s)",
        )

    def _check_freeze(self, gate_config: GateConfig, *, frozen_overridden: bool) -> GateCheckResult:
        windows: list[FreezeWindow] = list(gate_config.freeze_windows)
        state = is_frozen(windows, self.clock.now(), gate_config.timezone)
        if not state.frozen:
            return GateCheckResult(
                name=GateCheckName.NOT_FROZEN,
                status=GateCheckStatus.PASSED,
                detail="not in a freeze window",
            )
        if frozen_overridden:
            return GateCheckResult(
                name=GateCheckName.NOT_FROZEN,
                status=GateCheckStatus.PASSED,
                detail=f"freeze overridden by admin ({state.reason})",
            )
        until = state.until.isoformat() if state.until else "unknown"
        return GateCheckResult(
            name=GateCheckName.NOT_FROZEN,
            status=GateCheckStatus.FAILED,
            detail=f"environment is in a freeze window until {until} ({state.reason})",
        )


__all__ = [
    "CIReader",
    "DeploymentGateEvaluator",
    "PolicyReader",
    "SecurityReader",
    "ValidationReader",
]
