"""Synchronous deployment driver.

Drives a deployment through the FSM by performing the side effect appropriate to
the current state and emitting the next event, until a terminal or wait state
(``awaiting_approval``, pending provider) is reached. Mirrors F08's
``advance_workflow`` re-enqueue loop, but synchronous (the foundation is sync).
Both the API service and the Celery worker use it.

A change whose enforced risk class requires a gated rollout deploys as a canary
(#226): after the deploy it stays in ``canary`` while health is evaluated, and is
promoted after enough passing evaluations or aborted, and the previous version
restored through the provider, on a failing one. Missing health data is waited out
for the canary's grace period and is a breach after it.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from scf_contracts import RiskReader
from scf_contracts.exception_reasons import ExceptionReason
from scf_db.models.deployment import Deployment, Environment
from scf_db.paging import raise_page
from scf_deploy.engine import DeploymentStateMachine
from scf_deploy.errors import (
    DeployError,
    HealthCheckDeferredError,
    HealthCheckNotConfiguredError,
    ProviderNotConfiguredError,
)
from scf_deploy.freeze import Clock, SystemClock
from scf_deploy.gate import (
    CIReader,
    DeploymentGateEvaluator,
    PolicyReader,
    ReleaseReader,
    SecurityReader,
    ValidationReader,
)
from scf_deploy.health import HealthChecker, NullHealthChecker
from scf_deploy.providers import DeployProvider, NullDeployProvider
from scf_deploy.repository import DeploymentRepository
from scf_deploy.schemas import (
    DeployHandle,
    DeployRequest,
    DeployStatus,
    GateConfig,
    GateEvaluation,
    HealthCheckResult,
    HealthCheckSpec,
)
from scf_deploy.states import (
    TERMINAL_STATES,
    DeploymentEvent,
    DeploymentEventType,
    DeploymentKind,
    DeploymentState,
    DeploymentTrigger,
    HealthStatus,
)

logger = logging.getLogger(__name__)

ProviderResolver = Callable[[dict], DeployProvider]
HealthResolver = Callable[[dict], HealthChecker]
#: Records a rollout decision in the audit log: ``(action, deployment, metadata)``.
AuditHook = Callable[[str, Deployment, dict[str, Any]], object]


def _default_provider_resolver(config: dict) -> DeployProvider:
    if config.get("provider", "null") == "null":
        return NullDeployProvider()
    raise RuntimeError(f"no provider client configured for {config.get('provider')!r}")


def _default_health_resolver(config: dict) -> HealthChecker:
    return NullHealthChecker()


class DeploymentOrchestrator:
    def __init__(
        self,
        session: Session,
        *,
        workspace_id: uuid.UUID,
        engine: DeploymentStateMachine | None = None,
        provider_resolver: ProviderResolver | None = None,
        health_resolver: HealthResolver | None = None,
        policy: PolicyReader | None = None,
        ci: CIReader | None = None,
        validation: ValidationReader | None = None,
        security: SecurityReader | None = None,
        clock: Clock | None = None,
        max_steps: int = 64,
        risk: RiskReader | None = None,
        audit: AuditHook | None = None,
        release: ReleaseReader | None = None,
    ) -> None:
        self.session = session
        self.audit = audit
        self.workspace_id = workspace_id
        self.repo = DeploymentRepository(session, workspace_id=workspace_id)
        self.engine = engine or DeploymentStateMachine(session, workspace_id=workspace_id)
        self.provider_resolver = provider_resolver or _default_provider_resolver
        self.health_resolver = health_resolver or _default_health_resolver
        self.clock = clock or SystemClock()
        self.evaluator = DeploymentGateEvaluator(
            self.repo,
            policy=policy,
            ci=ci,
            validation=validation,
            security=security,
            clock=self.clock,
            risk=risk,
            release=release,
        )
        self.max_steps = max_steps

    # ------------------------------------------------------------------ drive
    def advance(self, deployment_id: uuid.UUID) -> DeploymentState:
        gated = False  # whether this call has evaluated the gate
        for _ in range(self.max_steps):
            dep = self.repo.get_or_404(deployment_id)
            state = dep.state
            if state in TERMINAL_STATES:
                break
            if state == DeploymentState.REQUESTED:
                self.engine.transition(dep.id, DeploymentEvent(type=DeploymentEventType.REQUEST))
            elif state == DeploymentState.GATE_EVALUATING:
                if not self._evaluate_gate(dep):
                    break  # awaiting human approval
                gated = True
            elif state == DeploymentState.AWAITING_APPROVAL:
                break
            elif state == DeploymentState.APPROVED:
                # It may have waited long for its approval. A rollback has no gate.
                if gated or dep.rollback_of is not None or self._gate_still_passes(dep):
                    self._trigger_deploy(dep)
            elif state == DeploymentState.DEPLOYING:
                if not self._poll_deploy(dep):
                    break  # provider pending; the worker's timer polls again
            elif state == DeploymentState.VERIFYING:
                if not self._run_health(dep):
                    break  # left to the worker
            elif state == DeploymentState.CANARY:
                if not self._evaluate_canary(dep):
                    break  # waiting for health data within the grace period
            elif state == DeploymentState.ROLLING_BACK:
                if not self._do_rollback(dep):
                    break  # the rollback's own deployment is still going
            else:  # pragma: no cover - defensive
                break
        return self.repo.get_or_404(deployment_id).state

    # ----------------------------------------------------------------- steps
    def _gate(self, dep: Deployment, *, persist: bool) -> GateEvaluation:
        """The gate's decision, with what the environment needs to deploy at all."""
        ev = self.evaluator.evaluate(dep.id, persist=persist)
        env = self._env_for(dep)
        for resolve, config in (
            (self.provider_resolver, env.provider_config if env else {}),
            (self.health_resolver, env.health_check if env else {}),
        ):
            try:
                resolve(dict(config or {}))
            except (ProviderNotConfiguredError, HealthCheckNotConfiguredError) as exc:
                ev.can_proceed = False
                ev.blocking_reasons.append(str(exc))
        if ev.rollout_strategy == "canary":
            dep.rollout = {"strategy": "canary", "evaluations": []}
            if ev.release:
                dep.rollout = {**dep.rollout, "release": ev.release}
            health = HealthCheckSpec.model_validate((env.health_check if env else {}) or {})
            if health.kind == "none":  # a canary nothing can judge is never started
                ev.can_proceed = False
                ev.blocking_reasons.append(
                    "the change's risk class requires a canary rollout, which needs a health "
                    f"check; none is configured for {dep.environment_name!r}"
                )
        return ev

    def _reject(self, dep: Deployment, reasons: list[str]) -> None:
        dep.failure_reason = "; ".join(reasons) or "gate blocked"
        self.engine.transition(
            dep.id,
            DeploymentEvent(
                type=DeploymentEventType.GATE_FAILED,
                payload={"blocking_reasons": reasons},
            ),
        )

    def _gate_still_passes(self, dep: Deployment) -> bool:
        """Evaluate an approved deployment's gate again; reject it when it no longer passes."""
        ev = self._gate(dep, persist=False)  # the recorded checks stay those that were approved
        if ev.requires_human_approval and not self.repo.distinct_approver_count(dep.id):
            ev.can_proceed = False
            ev.blocking_reasons.append("the deployment now needs a person's approval")
        if not ev.can_proceed:
            self._reject(dep, ev.blocking_reasons)
        return ev.can_proceed

    def _evaluate_gate(self, dep: Deployment) -> bool:
        ev = self._gate(dep, persist=True)
        if not ev.can_proceed:
            self._reject(dep, ev.blocking_reasons)
            return True
        if ev.requires_human_approval:
            self.engine.transition(
                dep.id, DeploymentEvent(type=DeploymentEventType.GATE_REQUIRES_APPROVAL)
            )
            return False
        self.engine.transition(
            dep.id,
            DeploymentEvent(type=DeploymentEventType.GATE_PASSED, payload=dict(ev.release or {})),
        )
        return True

    def _audit_release(self, action: str, dep: Deployment, **verdict: Any) -> None:
        """Audit a deployment that a standing authorisation released (#623)."""
        release = (dep.rollout or {}).get("release")
        if release and self.audit is not None:
            self.audit(action, dep, {**release, **verdict})

    def _env_for(self, dep: Deployment) -> Environment | None:
        return self.session.get(Environment, dep.environment_id)

    def _trigger_deploy(self, dep: Deployment) -> None:
        env = self._env_for(dep)
        config = dict(env.provider_config or {}) if env else {}
        req = DeployRequest(
            deployment_id=dep.id,
            repo_id=dep.repo_id,
            environment=dep.environment_name,
            commit_sha=dep.commit_sha,
            artifact_ref=dep.artifact_ref,
            config=config,
        )
        try:
            handle = self.provider_resolver(config).trigger(req)
        except DeployError as exc:
            self.engine.transition(dep.id, DeploymentEvent(type=DeploymentEventType.DEPLOY_STARTED))
            self._audit_release("deployment.released", dep)
            self._fail_deploy(dep, str(exc))
            return
        dep.provider_name = handle.provider
        dep.provider_external_id = handle.external_id
        dep.provider_url = handle.url
        self.session.flush()
        self.engine.transition(dep.id, DeploymentEvent(type=DeploymentEventType.DEPLOY_STARTED))
        self._audit_release("deployment.released", dep)
        # The provider is deploying: keep that whatever a later step does.
        self.session.commit()

    def _fail_deploy(self, dep: Deployment, reason: str) -> None:
        dep.failure_reason = reason
        self.engine.transition(
            dep.id,
            DeploymentEvent(type=DeploymentEventType.DEPLOY_FAILED, payload={"detail": reason}),
        )

    def _poll_deploy(self, dep: Deployment) -> bool:
        env = self._env_for(dep)
        config = dict(env.provider_config or {}) if env else {}
        handle = DeployHandle(
            provider=dep.provider_name or "",
            external_id=dep.provider_external_id or "",
            url=dep.provider_url,
            repo_id=dep.repo_id,
        )
        try:
            status = self.provider_resolver(config).get_status(handle)
        except Exception as exc:  # not an answer: ask again until the deploy times out
            logger.warning("could not read the status of deployment %s", dep.id, exc_info=True)
            status = DeployStatus(state="in_progress", detail=str(exc))
        if not status.finished:
            limit = GateConfig.model_validate((env.gate_config if env else {}) or {})
            started = dep.started_at or self.clock.now()
            if started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            if (self.clock.now() - started).total_seconds() < limit.deploy_timeout_s:
                return False
            detail = f"no result within {limit.deploy_timeout_s}s"
            if status.detail:
                detail += f": {status.detail}"
            status = DeployStatus(state="error", detail=detail, finished=True)
        if status.state == "success":
            self.engine.transition(
                dep.id, DeploymentEvent(type=DeploymentEventType.DEPLOY_SUCCEEDED)
            )
        else:
            self._fail_deploy(dep, status.detail or f"deploy {status.state}")
        return True

    def _run_health(self, dep: Deployment) -> bool:
        """Judge a deployment by its health check; ``False`` when this process may not."""
        env = self._env_for(dep)
        spec = HealthCheckSpec.model_validate((env.health_check if env else {}) or {})
        try:
            checker = self.health_resolver(env.health_check if env else {})
            result = checker.check(spec, deployment_id=dep.id)
        except HealthCheckDeferredError:
            return False
        except HealthCheckNotConfiguredError as exc:
            result = HealthCheckResult(status=HealthStatus.UNKNOWN, attempts=0, detail=str(exc))
        dep.health_status = result.status
        self.session.flush()
        if result.status == HealthStatus.PASSING:
            self.engine.transition(dep.id, DeploymentEvent(type=DeploymentEventType.HEALTH_PASSED))
        else:
            dep.failure_reason = f"health check failed: {result.detail}"
            self.engine.transition(
                dep.id,
                DeploymentEvent(
                    type=DeploymentEventType.HEALTH_FAILED,
                    payload={"detail": result.detail},
                ),
            )
        return True

    def _evaluate_canary(self, dep: Deployment) -> bool:
        """One health evaluation of a canary; ``False`` while it waits for health data."""
        env = self._env_for(dep)
        health = (env.health_check if env else {}) or {}
        canary = GateConfig.model_validate((env.gate_config if env else {}) or {}).canary
        now = self.clock.now()
        rollout = dict(dep.rollout or {"strategy": "canary"})
        started = datetime.fromisoformat(rollout.setdefault("started_at", now.isoformat()))
        if HealthCheckSpec.model_validate(health).kind == "none":  # removed since the gate
            self._abort_canary(dep, "the environment no longer has a health check")
            return True
        try:
            result = self.health_resolver(health).check(
                HealthCheckSpec.model_validate(health), deployment_id=dep.id
            )
        except HealthCheckDeferredError:
            return False
        except Exception as exc:  # a checker that cannot answer gives no health data
            result = HealthCheckResult(
                status=HealthStatus.UNKNOWN, attempts=0, detail=f"health check error: {exc}"
            )
        evaluation = {"at": now.isoformat(), "status": result.status.value, "detail": result.detail}
        evaluations = [*rollout.get("evaluations", []), evaluation]
        dep.rollout = {**rollout, "evaluations": evaluations}
        dep.health_status = result.status
        self.session.flush()
        if result.status == HealthStatus.PASSING:
            passed = sum(e["status"] == HealthStatus.PASSING.value for e in evaluations)
            if passed >= canary.evaluations:
                dep.rollout = {**dep.rollout, "decision": "promoted"}
                self.engine.transition(
                    dep.id,
                    DeploymentEvent(
                        type=DeploymentEventType.CANARY_PROMOTED,
                        payload={"evaluations": evaluations},
                    ),
                )
                self._audit_release("deployment.canary_promoted", dep, verdict="promoted")
            return True
        if result.status == HealthStatus.FAILING:
            self._abort_canary(dep, f"health check failing: {result.detail}")
            return True
        waited = (now - started).total_seconds()
        if waited < canary.grace_s:
            return False
        self._abort_canary(
            dep,
            f"no health data {waited:.0f}s into the canary, past its {canary.grace_s}s grace "
            f"period: {result.detail}",
        )
        return True

    def _abort_canary(self, dep: Deployment, signal: str) -> None:
        """Abort a breached canary, whatever ``auto_rollback`` says, and restore the
        previous version when the provider can; otherwise fail it for a person."""
        env = self._env_for(dep)
        try:
            provider = self.provider_resolver(dict(env.provider_config or {}) if env else {})
            can_restore = provider.supports_native_rollback()
        except ProviderNotConfiguredError:
            can_restore = False
        dep.rollout = {**(dep.rollout or {}), "decision": "aborted", "breach": signal}
        dep.failure_reason = f"canary aborted: {signal}"
        if not can_restore:
            dep.failure_reason += (
                "; the provider cannot restore the previous version: a person must restore it"
            )
        self.engine.transition(
            dep.id,
            DeploymentEvent(
                type=DeploymentEventType.CANARY_BREACHED,
                payload={"signal": signal, "provider_can_restore": can_restore},
            ),
        )
        if can_restore:
            self._do_rollback(dep)
        else:
            self._page_unrestored(dep)
        if self.audit is not None:
            self.audit(
                "deployment.canary_aborted",
                dep,
                {
                    **((dep.rollout or {}).get("release") or {}),
                    "signal": signal,
                    "rollback": dep.state.value if can_restore else "needs_person",
                    "state": dep.state.value,
                },
            )

    def _do_rollback(self, dep: Deployment) -> bool:
        """Restore the last good version; ``False`` while its deployment is still going."""
        rollback = self.repo.rollback_for(dep.id) or self.start_rollback(dep)
        if rollback is None:
            self._fail_rollback(dep, "no last-good artifact to roll back to")
            return True
        final = self.advance(rollback.id)
        if final not in TERMINAL_STATES:
            return False
        if final == DeploymentState.SUCCEEDED:
            self.engine.transition(
                dep.id, DeploymentEvent(type=DeploymentEventType.ROLLBACK_SUCCEEDED)
            )
        else:
            self._fail_rollback(dep, "rollback deployment did not succeed")
        return True

    def _fail_rollback(self, dep: Deployment, reason: str) -> None:
        dep.failure_reason = reason
        self.engine.transition(dep.id, DeploymentEvent(type=DeploymentEventType.ROLLBACK_FAILED))
        if (dep.rollout or {}).get("decision") == "aborted":
            self._page_unrestored(dep)

    def _page_unrestored(self, dep: Deployment) -> None:
        """A breached canary is still live: page a person (#625)."""
        raise_page(
            self.session,
            dep.workspace_id,
            ExceptionReason.CANARY_RESTORE_FAILED,
            key=f"deployment:{dep.id}",
            link="/deployments",
        )

    def start_rollback(
        self, dep: Deployment, *, initiated_by: str = "system:rollback"
    ) -> Deployment | None:
        """A deployment of the last good version, which :meth:`advance` then drives.

        It deploys at once, unless the environment's ``rollback_requires_approval`` has it
        wait for a person. ``None`` when there is no good version.
        """
        target = self.repo.last_good(dep.environment_id, exclude_id=dep.id)
        if target is None:
            return None
        env = self._env_for(dep)
        gate = GateConfig.model_validate((env.gate_config if env else {}) or {})
        waits = gate.rollback_requires_approval
        state = DeploymentState.AWAITING_APPROVAL if waits else DeploymentState.APPROVED
        rollback = self.repo.create_deployment(
            project_id=dep.project_id,
            pipeline_id=dep.pipeline_id,
            environment_id=dep.environment_id,
            environment_name=dep.environment_name,
            repo_id=dep.repo_id,
            commit_sha=target.commit_sha,
            artifact_ref=target.artifact_ref,
            from_environment_name=dep.from_environment_name,
            kind=DeploymentKind.ROLLBACK,
            rollback_of=dep.id,
            state=state,
            trigger=DeploymentTrigger.ROLLBACK,
            initiated_by=initiated_by,
        )
        # Record the rollback start as its first transition (audit).
        self.repo.append_transition(
            rollback,
            from_state=DeploymentState.REQUESTED.value,
            to_state=state.value,
            event="rollback_initiated",
            actor=initiated_by,
            effects=[] if waits else ["trigger_deploy"],
        )
        return rollback


__all__ = ["AuditHook", "DeploymentOrchestrator", "HealthResolver", "ProviderResolver"]
