"""Real services for the Temporal workflow's activities (issue #170).

Each function here returns the callable ``WorkflowActivities`` invokes for one
activity. An activity with no service here keeps refusing (ADR-0007).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import subprocess
import sys
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import yaml
from sqlalchemy import and_, select
from sqlalchemy.orm import Session, sessionmaker
from temporalio.exceptions import ApplicationError

from scf_agent.sandbox import resolve_sandbox_settings
from scf_agent.sandbox.settings import SandboxSettings, sandbox_toolchain
from scf_api.observability.redaction import redact_text
from scf_api.realtime.approval_events import create_published, decided, publish_sync, relay_url
from scf_api.services.agent_dispatch import (
    EXECUTION_TARGET_KEY,
    EXTERNAL_RUNNER,
    STRIPPED_CONTEXT,
    repo_connected,
    runner_ignores,
)
from scf_api.services.attestation_service import AttestationService
from scf_api.services.change_audit import select_for_audit
from scf_api.services.external_runs import RUNNER_REPORT_KEY
from scf_api.services.held_out import record_result, scenarios_for_run
from scf_api.services.projection_service import (
    criteria_without_task,
    own_criteria,
    read_spec,
    spec_criteria,
)
from scf_api.services.repairs import proposal_for
from scf_api.services.run_plan import PlanChanged, approved_plan, plan_gate_skip
from scf_api.services.spec_facts import changed_since_approval
from scf_api.services.workflow_gate_hook import GATE_BLOCKED, STEP_SUBJECT, agent_actor_for_run
from scf_approval.models import ApprovalRequest as DomainApprovalRequest
from scf_approval.models import GateType
from scf_contracts import (
    AgentObjective,
    AgentRunResult,
    CodeHost,
    ExecutionMode,
    GatedChange,
    ModelClient,
    Policy,
    RepoTarget,
    RiskReader,
)
from scf_contracts import RunStatus as ResultStatus
from scf_contracts.audit import canonical_json
from scf_contracts.autonomy import PolicyApproval
from scf_contracts.review import ReviewVerdict
from scf_contracts.run_context import (
    CHECKS_KEY,
    CRITERIA_KEY,
    CRITERION_PROOF_CHECK,
    DELIVERY_KEY,
    HELD_OUT_CHECK,
    HELD_OUT_KEY,
    INDEPENDENT_REVIEW_CHECK,
    INSTRUCTION_FILES_KEY,
    KNOWLEDGE_FAILED_KEY,
    MERGE_GUARD_KEY,
    MUTATION_KEY,
    POLICY_HELD_KEY,
    PRECONDITIONS_UNMET_KEY,
    PULL_REQUEST_KEY,
    RED_TEAM_CHECK,
    REPOSITORIES_KEY,
    REVIEWS_KEY,
    SPEC_FACTS_TOLD_KEY,
    TESTS_MODIFIED_KEY,
)
from scf_contracts.run_events import RunEventDraft, RunEventType
from scf_db.default_branch import resolve_task_bases
from scf_db.factory_pause import pauses_in_force, target_repos
from scf_db.models import (
    AgentRun,
    AgentRunEvent,
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStatus,
    Attestation,
    ExternalRun,
    KnowledgeSource,
    KnowledgeSyncRun,
    SkillProfile,
    Task,
    User,
    WorkflowRun,
)
from scf_db.models.enums import ApprovalGate, RunStatus, UserRole
from scf_db.models.held_out import SCENARIO_APPROVED
from scf_db.models.runs import WorkflowStationVisit
from scf_integrations.code_hosts import CodeHostUnsupported, GitHubAppCredentials
from scf_policy.dependency_gate import AdvisorySource, RegistryClient
from scf_policy.secret_gate import SECRET_SCAN_CHECK
from scf_spec import CellStatus
from scf_spec.gates import IMPLEMENTABLE_STATUSES
from scf_worker.advisories import advisory_source
from scf_worker.agent_runner import _commits_ahead, configured_model, run_agent_objective
from scf_worker.approval_activity import (
    build_approval_service,
    expire_open_gates,
    make_create_approval_fn,
)
from scf_worker.clarifier import CLARIFICATIONS_KEY
from scf_worker.code_hosts import run_code_host
from scf_worker.criterion_audit import CRITERION_AUDIT_CHECK, audit_criteria
from scf_worker.criterion_proof import (
    NO_TESTS_COMMAND,
    UNPROVEN,
    proof_summary,
    prove_criteria,
)
from scf_worker.diff_gates import PublicRegistry, diff_gate_checks
from scf_worker.dispatch import (
    RepositoryUnavailable,
    objective_for_task,
    resolve_run_repository,
    split_repo_name,
    workspace_mirrors,
)
from scf_worker.dispatch import run_mirror as _mirror
from scf_worker.external_delivery import prepare_external_run
from scf_worker.finalizer import Pusher, github_code_host, push_and_open_pr, push_branch
from scf_worker.held_out_check import HOOKS_CHANGED, changed_test_hooks, run_scenario
from scf_worker.held_out_drafting import VERIFIER_ROLE
from scf_worker.launched_runs import run_in_unit
from scf_worker.model_fallback import ADVERSARY, REVIEWER
from scf_worker.multi_repo_run import (
    REVISION_BRANCHES_KEY,
    check_each,
    claim_repositories,
    group_readiness,
    merge_plan,
    open_group,
    pull_request_records,
    record_workspaces,
    repositories_to_check,
    repository_artifacts,
    repository_target,
    repository_view,
    revision_branches,
    several_code_hosts,
)
from scf_worker.mutation_check import mutation_facts
from scf_worker.readiness import REPOSITORY_GAPS, Gap, readiness_gaps
from scf_worker.red_team import ADVERSARY_OFF, RED_TEAM_OFF, adversary_model, attack_change
from scf_worker.review import (
    REVIEWER_ROLE,
    REVIEWER_UNSURE,
    HomogeneousReviewerError,
    ReviewerRefused,
    builder_models,
    doubt,
    independent_model,
    metered_check_client,
    refuse_silent_cli,
    review_change,
    reviewer_client,
    reviewer_model,
)
from scf_worker.review_rules import POLICY_COMMIT_KEY, policy_at, review_rules_stamp
from scf_worker.run_events import RunEventSink
from scf_worker.run_executor import INLINE, configured_executor
from scf_worker.run_knowledge import supply_knowledge
from scf_worker.run_workspace import (
    E2E_CHECK,
    E2E_NONE_DECLARED,
    E2E_NOT_REQUIRED,
    NO_DECLARED_CHECKS,
    REVISION_BRANCH_KEY,
    SETUP_CHECK,
    CheckRun,
    activity_deadline,
    e2e_not_run_reason,
    run_declared_checks,
    run_e2e_check,
)
from scf_worker.station_agent import run_station_agent
from scf_worker.tasks.approvals import _expire_gate, _to_domain
from scf_workflow.exceptions import WorkflowError
from scf_workflow.red_team_gate import (
    RED_TEAM_REQUIRED,
    REDTEAM_BLOCKED,
    REDTEAM_NOT_RUN,
    ensure_red_team_verdict,
    red_team_passes,
)
from scf_workflow.temporal.activities import (
    ApprovalFn,
    FactoryPausedFn,
    GuardInputsFn,
    NotifyFn,
    OpenPrFn,
    RedTeamFn,
    RunAgentFn,
    RunChecksFn,
    StationGateFn,
    WithdrawGateFn,
)
from scf_workflow.temporal.ids import station_visit_id
from scf_workflow.temporal.payloads import (
    AgentRunResultDTO,
    ApprovalInput,
    ChecksResult,
    FactoryGateInput,
    GuardInputs,
    GuardInputsRequest,
    NotifyInput,
    OpenPrInput,
    OpenPrResult,
    RedTeamInput,
    RedTeamResult,
    RunAgentInput,
    RunChecksInput,
    StationGateInput,
    StationGateResult,
    WithdrawGateInput,
)
from scf_workflow.temporal.station_workflow import ATTESTATION_MISSING

__all__ = [
    "agent_run_service",
    "approval_service",
    "guard_inputs_service",
    "notify_service",
    "open_pr_service",
    "open_station_gate_service",
    "read_station_gate_service",
    "red_team_service",
    "run_checks_service",
]

#: The run-context key naming the optional preconditions a workspace has not configured.
NOT_IN_USE_KEY = "preconditions_not_in_use"
#: How long a gate waits to learn whether an agent could run (#793). A read of the
#: repository that takes longer than this opens the gate without the answer.
_PRECONDITIONS_READ_SECONDS = 15
#: Why the reviewer reads the instruction files the change touches first (#396).
_INSTRUCTIONS_WHY = (
    "The change edits files agents load as instructions: they change what later "
    "agent sessions are told, so judge them as instructions, not as code."
)
#: Why the reviewer reads the test files the change modifies before the rest (#390).
_TESTS_MODIFIED_WHY = (
    "The change modifies these tests without deleting or skipping any: "
    "check that each still tests what it did before."
)

logger = logging.getLogger(__name__)


def _owned_run(session: Session, run_id: uuid.UUID, workspace_id: uuid.UUID) -> WorkflowRun:
    """The workflow run, or a refusal when it is not in the caller's workspace."""
    run = session.get(WorkflowRun, run_id)
    if run is None or run.workspace_id != workspace_id:
        raise ApplicationError(
            f"workflow run {run_id} does not exist in workspace {workspace_id}",
            type="WorkflowRunNotFound",
            non_retryable=True,
        )
    return run


def red_team_service(factory: sessionmaker[Session]) -> RedTeamFn:
    """Record the run's red-team verdict once per phase. No adversary is wired yet,
    so the row is ``not_run`` with its reason, as the V1 engine records (#174)."""

    def scan(inp: RedTeamInput) -> RedTeamResult:
        with factory() as session:
            _owned_run(session, inp.workflow_run_id, inp.workspace_id)
            row, _ = ensure_red_team_verdict(
                session,
                inp.workspace_id,
                workflow_run_id=inp.workflow_run_id,
                task_id=inp.task_id,
                phase=inp.phase,
                coder_model=inp.coder_model,
            )
            session.commit()
            return RedTeamResult(
                verdict=row.verdict,
                kind=row.kind,
                evidence=dict(row.evidence),
                adversary_model=row.adversary_model,
                coder_model=row.coder_model,
            )

    return scan


def approval_service(factory: sessionmaker[Session]) -> ApprovalFn:
    """Open the gate's approval request, refusing a run outside the caller's workspace.

    The request itself is opened by ``approval_activity.make_create_approval_fn``. The
    ``pr`` gate marks the run ready for a person: it may be selected for audit then,
    before any later outcome (#403).
    """
    create = make_create_approval_fn(factory)

    async def create_for_owned_run(inp: ApprovalInput) -> uuid.UUID | PolicyApproval:
        with factory() as session:
            run = _owned_run(session, inp.workflow_run_id, inp.workspace_id)
            if inp.gate == "pr":
                builder = _latest_agent_run(session, inp.workflow_run_id, inp.workspace_id)
                criteria = (builder.inputs or {}).get("acceptance_criteria") if builder else None
                select_for_audit(session, run, [str(c.get("id")) for c in criteria or []])
                session.commit()
        if inp.gate != "pr":
            await _record_preconditions_before_gate(factory, inp)
        return await create(inp)

    return create_for_owned_run


async def _record_preconditions_before_gate(
    factory: sessionmaker[Session], inp: ApprovalInput
) -> None:
    """Record whether an agent could run, for the person at the gate to see (#793).

    It never keeps the gate from opening: the run reads the same again before its agent.
    """
    try:
        # Read off the loop and write here, so a read that times out writes no stale answer.
        _, recorded = await asyncio.wait_for(
            asyncio.to_thread(_read_preconditions, factory, inp.workflow_run_id, inp.workspace_id),
            _PRECONDITIONS_READ_SECONDS,
        )
        _record_on_run(factory, inp.workflow_run_id, inp.workspace_id, recorded)
    except Exception:
        logger.warning(
            "could not read whether run %s can start an agent", inp.workflow_run_id, exc_info=True
        )


def withdraw_gate_service(factory: sessionmaker[Session]) -> WithdrawGateFn:
    """Withdraw a gate request whose run went on without a decision (#614)."""

    def withdraw(inp: WithdrawGateInput) -> int:
        return expire_open_gates(
            factory,
            workflow_run_id=inp.workflow_run_id,
            workspace_id=inp.workspace_id,
            actor=inp.actor,
            reason=inp.reason,
            gate=GateType(inp.gate),
        )

    return withdraw


def _gate_refused(reason: str) -> ApplicationError:
    return ApplicationError(reason, type="StationGateRefused", non_retryable=True)


def _station_gate(session: Session, inp: StationGateInput) -> ApprovalRequest | None:
    """The visit's gate in any status; refuses a request on its subject it did not open.

    Only the worker opens ``step`` gates (``POST /approvals`` refuses them), so the
    visit's one request names its run, gate, state and visit, and the run's agent asked.
    """
    run = inp.workflow_run_id
    rows = session.scalars(
        select(ApprovalRequest).where(
            ApprovalRequest.workspace_id == inp.workspace_id,
            ApprovalRequest.subject_type == STEP_SUBJECT,
            ApprovalRequest.subject_id == station_visit_id(run, inp.state, inp.visit),
        )
    ).all()
    ours = (run, inp.gate, agent_actor_for_run(run), {"run": str(run), "state": inp.state})
    for row in rows:
        payload = {k: row.payload.get(k) for k in ("run", "state")}
        named = (row.workflow_run_id, row.gate.value, row.requested_actor, payload)
        if named != ours or row.payload.get("visit") != inp.visit or len(rows) > 1:
            raise _gate_refused(f"approval request {row.id} is not the gate of this visit")
    return rows[0] if rows else None


def open_station_gate_service(factory: sessionmaker[Session]) -> StationGateFn:
    """Open a human station visit's approval request, once (spec K §4.2).

    A request the visit already has, in any status, is returned instead: the approval
    service reuses only a pending one, so a retry after a quick decision would open a
    second gate. A ``pr`` gate carries the repository's review rules, which may raise
    its quorum, as a feature run's does.
    """
    redis_url = relay_url()

    async def open_gate(inp: StationGateInput) -> StationGateResult:
        with factory() as session:
            run = _owned_run(session, inp.workflow_run_id, inp.workspace_id)
            row = _station_gate(session, inp)
            if row is not None:
                return StationGateResult(row.id, row.status.value)
            task = session.get(Task, run.task_id)
            task_id, project_id = run.task_id, task.project_id if task is not None else None
            if task is not None and resolve_task_bases(session, inp.workspace_id, task):
                session.commit()
            targets = task.repo_targets if task is not None else []
        payload: dict[str, Any] = {
            "run": str(inp.workflow_run_id),
            "state": inp.state,
            "visit": inp.visit,
            "summary": inp.summary,
        }
        if inp.gate == GateType.PR.value:
            target = AgentObjective(objective="review rules", repo_targets=targets)
            if (repo := target.primary_repo_target) is not None:
                with factory() as session:  # only a repository this workspace connected
                    if not repo_connected(session, inp.workspace_id, repo.repo):
                        raise _gate_refused(f"{repo.repo} is not connected to this workspace")
                try:  # fetched as an agent run fetches it; review_rules_stamp needs the mirror
                    _mirror(inp.workspace_id, repo.repo, inp.workflow_run_id)
                except RepositoryUnavailable as exc:
                    raise _gate_refused(f"the pr gate cannot read {repo.repo}: {exc}") from exc
            payload |= review_rules_stamp(factory, workspace_id=inp.workspace_id, task_id=task_id)
        service = build_approval_service(factory)
        request = await create_published(
            service,
            redis_url=redis_url,
            workspace_id=inp.workspace_id,
            gate_type=GateType(inp.gate),
            subject_type=STEP_SUBJECT,
            subject_id=station_visit_id(inp.workflow_run_id, inp.state, inp.visit),
            workflow_run_id=inp.workflow_run_id,
            task_id=task_id,
            project_id=project_id,
            title=inp.summary or f"{inp.gate} approval for {inp.state}",
            requested_actor=agent_actor_for_run(inp.workflow_run_id),
            required_approvals=inp.required_approvals,
            expires_at=inp.expires_at,
            gate_payload=payload,
        )
        if _visit_cancelled(factory, inp):
            # Cancelled while this opened: the cancel's cleanup may have run before the
            # request existed. The visit is marked cancelled before that cleanup runs.
            await service.expire(request, actor="system", reason="run_cancelled")
            _announce_expired(redis_url, request)
        return StationGateResult(request.id, request.status.value)

    return open_gate


def _visit_cancelled(factory: sessionmaker[Session], inp: StationGateInput) -> bool:
    visit_id = station_visit_id(inp.workflow_run_id, inp.state, inp.visit)
    with factory() as session:
        return (
            session.scalar(
                select(WorkflowStationVisit.status).where(WorkflowStationVisit.id == visit_id)
            )
            == "cancelled"
        )


def _announce_expired(redis_url: str | None, request: DomainApprovalRequest) -> None:
    """Tell ``/ws`` clients the gate expired, as the SLA sweep does."""
    publish_sync(redis_url, decided(request, decided_by="system", surface="system"))


def _attested(session: Session, row: ApprovalRequest) -> bool | None:
    """Whether an approved ``pr`` gate's attestation is recorded for its run.

    ``None`` while the gate hook may still be recording it: the decision is written
    before the hook runs, and the hook stamps either the attestation's id or a block.
    """
    proof = row.payload.get("attestation_id")
    if proof is None:
        blocked = (row.payload.get("workflow_event") or {}).get("status") == GATE_BLOCKED
        return False if blocked else None
    try:
        attestation_id = uuid.UUID(str(proof))
    except ValueError:
        return False
    found = session.scalar(
        select(Attestation.id).where(
            Attestation.id == attestation_id,
            Attestation.workspace_id == row.workspace_id,
            Attestation.workflow_run_id == row.workflow_run_id,
        )
    )
    return found is not None


#: The vote that resolves a gate to each decided status.
_VOTE_FOR_STATUS = {
    ApprovalStatus.APPROVED: "approve",
    ApprovalStatus.REJECTED: "reject",
    ApprovalStatus.CHANGES_REQUESTED: "request_changes",
}


def _decider(session: Session, row: ApprovalRequest) -> str:
    """``user:<id>`` of whoever decided ``row``, once every voter is a person of its workspace.

    An agent (an agent-runner user), an outsider, or a status no vote stands behind (an
    automation or system write) refuses: it is never an outcome (ADR-0020).
    """
    votes: dict[uuid.UUID, str] = dict(
        session.execute(
            select(ApprovalDecision.approver_user_id, ApprovalDecision.decision).where(
                ApprovalDecision.approval_request_id == row.id
            )
        ).all()
    )
    people = set(
        session.scalars(
            select(User.id).where(
                User.id.in_(votes),
                User.workspace_id == row.workspace_id,
                User.role != UserRole.AGENT_RUNNER,
            )
        )
    )
    decider = row.decided_by_id
    vote = votes.get(decider) if decider is not None else None
    if vote is None or vote != _VOTE_FOR_STATUS.get(row.status) or people != set(votes):
        raise _gate_refused(f"approval request {row.id} was not decided by a person")
    return f"user:{decider}"


def read_station_gate_service(factory: sessionmaker[Session]) -> StationGateFn:
    """Read a human station visit's gate and its decisions (spec K §4.2, ADR-0020).

    A decision is the outcome only on this visit's request and only when a person of
    the run's workspace made it; anything else refuses, so the station fails rather
    than move on a decision nobody may make. An approved ``pr`` gate counts only once
    the attestation for it is recorded; without one the outcome is
    ``attestation_missing``, which parks the run (fail closed, as feature runs block).
    Past the deadline (``expire``) a gate still pending expires with the SLA sweep's
    conditional update, which never overwrites a decision that landed first, and the
    expiry is announced as the sweep announces it.
    """
    redis_url = relay_url()

    def read(inp: StationGateInput) -> StationGateResult:
        with factory() as session:
            _owned_run(session, inp.workflow_run_id, inp.workspace_id)
            row = _station_gate(session, inp)
            if row is None:
                raise _gate_refused(f"{inp.state}#{inp.visit} has no gate")
            if row.status is ApprovalStatus.PENDING and inp.expire:
                if _expire_gate(session, row, datetime.now(UTC)):
                    session.commit()
                    _announce_expired(redis_url, _to_domain(row))
                    return StationGateResult(row.id, ApprovalStatus.EXPIRED.value)
                session.refresh(row)  # decided since it was read
            if row.status in (ApprovalStatus.PENDING, ApprovalStatus.EXPIRED):
                return StationGateResult(row.id, row.status.value)
            actor = _decider(session, row)
            if row.gate is ApprovalGate.PR and row.status is ApprovalStatus.APPROVED:
                attested = _attested(session, row)
                if attested is None and not inp.expire:
                    return StationGateResult(row.id, ApprovalStatus.PENDING.value)
                if not attested:
                    return StationGateResult(row.id, ATTESTATION_MISSING, actor=actor)
            return StationGateResult(row.id, row.status.value, actor=actor)

    return read


def _policy_held(workspace_id: uuid.UUID, repo: str, base: str, run_id: uuid.UUID) -> str | None:
    """Why the base branch's policy does not count as loaded; ``None`` when it does.

    The mirror is fetched first when code host credentials exist, so the file is the
    base branch's current one; with no credentials and no mirror nothing is readable.
    A policy, or the default with no file, that declares no check command holds the run
    (#272): the checks come from the base branch, so every agent run would fail them.
    """
    try:
        mirror = _mirror(workspace_id, repo, run_id)
    except RepositoryUnavailable:
        return "repository_unavailable"
    try:
        policy = policy_at(mirror, base)
    except (ValueError, yaml.YAMLError):  # a git failure raises on, so the activity retries
        return "policy_invalid"
    return None if policy is not None and policy.commands else "no_checks_declared"


#: The merge guard's CI read: check runs on the one repository, nothing else (#280).
CI_TOKEN_PERMISSIONS: dict[str, str] = {"checks": "read"}


class CiUnreadable(RuntimeError):
    """CI could not be read for the run; it does not count as green."""


def commit_ci(
    repo: str,
    ref: str,
    *,
    workspace_id: uuid.UUID,
    run_id: uuid.UUID,
    session_factory: sessionmaker[Session],
    transport: httpx.BaseTransport | None = None,
) -> tuple[bool, str, list[dict[str, Any]]]:
    """CI on commit ``ref`` as the code host reports it, read with a token for ``repo`` alone."""
    split_repo_name(repo)
    host = run_code_host(
        workspace_id, repo, run_id=run_id, session_factory=session_factory, transport=transport
    )
    if host is None:
        raise CiUnreadable("no code host credentials for this workspace")
    return host.ci_verdict(repo, ref, token=host.token(repo, CI_TOKEN_PERMISSIONS))


def _head_proof(context: dict[str, Any], *heads: str) -> dict[str, dict[str, Any]] | None:
    """Each criterion's proof in the run's latest check attempt on each of ``heads`` (#384),
    by id, with the spec version it was made against; ``None`` when no attempt recorded one.

    An attempt judges a criterion in one repository (#381). When a later attempt judged it
    in another, the later result counts.
    """
    latest: dict[str, dict[str, Any]] = {}
    for a in sorted(context.get(CHECKS_KEY, []), key=lambda a: a.get("attempt", 0)):
        if a.get("head_commit") in heads and a.get(CRITERIA_KEY) is not None:
            latest[a["head_commit"]] = a
    if not latest:
        return None
    return {
        str(c.get("id")): {**c, "spec_version": a.get("spec_version", 0)}
        for a in sorted(latest.values(), key=lambda a: a.get("attempt", 0))
        for c in a[CRITERIA_KEY]
    }


def _person_approved(session: Session, run: WorkflowRun) -> bool:
    """A person approved the run's ``pr`` gate through the approvals service (#392)."""
    approved = session.scalar(
        select(ApprovalRequest.id).where(
            ApprovalRequest.workflow_run_id == run.id,
            ApprovalRequest.workspace_id == run.workspace_id,
            ApprovalRequest.gate == ApprovalGate.PR,
            ApprovalRequest.status == ApprovalStatus.APPROVED,
            ApprovalRequest.decided_by_id.is_not(None),
        )
    )
    return approved is not None


def _words(text: Any) -> str:
    """``text`` without its line breaks and spacing, which a tracker may change."""
    return " ".join(str(text or "").split())


def _verdict(source: str, problems: dict[str, list[str]]) -> tuple[bool, str]:
    """``(validated, reason)``: the reason names each criterion not validated, by why."""
    named = "; ".join(f"{why}: {', '.join(ids)}" for why, ids in problems.items() if ids)
    return (False, f"{source}: {named}") if named else (True, source)


def _task_criteria_validated(
    session: Session, task: Task, run: WorkflowRun, proof: dict[str, dict[str, Any]] | None
) -> tuple[bool, str]:
    """A task with no spec: its criteria, and the builder's, proven by the run on its head."""
    builder = _latest_agent_run(session, run.id, run.workspace_id)
    given = (builder.inputs or {}).get("acceptance_criteria") or [] if builder else []
    ids = [
        str(c.get("id") if isinstance(c, dict) else c) for c in [*task.acceptance_criteria, *given]
    ]
    if not ids:
        return True, "no_spec"  # an issue-triggered run carries no drafted spec
    if proof is None:
        return False, "task_criteria: no criterion proof on the head commit"
    verdicts = {cid: (proof.get(cid) or {}).get("verdict") for cid in dict.fromkeys(ids)}
    waiting = [cid for cid, verdict in verdicts.items() if verdict == "waiting_for_person"]
    return _verdict(
        "task_criteria",
        {
            "unproven": [
                c for c, v in verdicts.items() if v not in ("proven", "waiting_for_person")
            ],
            "waiting for a person": waiting
            if waiting and not _person_approved(session, run)
            else [],
        },
    )


def _spec_validated(
    factory: sessionmaker[Session], session: Session, task: Task, run: WorkflowRun, *heads: str
) -> tuple[bool, str]:
    """Whether every criterion of the task is validated by a gate proof on ``heads`` (#392).

    They are the run's head commit, or that of each repository of a run over several (#381).
    With a spec, the spec must be approved, and the run must have proven on them each
    criterion its task carries (#828), worded as in the spec's current version. A
    criterion of the spec that no task carries does not hold the change, and the reason
    names it. The spec is read from the spec engine (#820). With no spec, the run's own
    proof on them decides for the task's criteria (``task_criteria``); a task with
    neither is ``no_spec``. A ``person`` criterion counts once a person approved the
    run's ``pr`` gate. Anything else, a store error included, is not validated.
    """
    proof = _head_proof(run.context, *heads)
    if task.spec_id is None:
        return _task_criteria_validated(session, task, run, proof)
    try:
        manifest, current = read_spec(session, task.workspace_id, task.spec_id)
        cells = spec_criteria(factory, task.workspace_id, task.spec_id, manifest, current)
        builder = _latest_agent_run(session, run.id, run.workspace_id)
        person_ok = _person_approved(session, run)
        unowned = criteria_without_task(session, task, [c.criterion_id for c in cells])
    except Exception as exc:  # fail closed: an unreadable spec or store validates nothing
        logger.warning("the spec of workflow run %s could not be read", run.id)
        return False, f"spec_unreadable: {type(exc).__name__}"
    approved = manifest.status in IMPLEMENTABLE_STATUSES
    spec_text = {c.id: _words(c.text) for c in manifest.acceptance_criteria}
    given = (builder.inputs or {}).get("acceptance_criteria") or [] if builder else []
    reworded = {  # the task's or the builder's wording is not the approved spec's
        str(c.get("id"))
        for c in [*task.acceptance_criteria, *given]
        if isinstance(c, dict)
        and "text" in c
        and _words(c["text"]) != spec_text.get(str(c.get("id")))
    }
    status = {c.criterion_id: c.status for c in cells}
    problems: dict[str, list[str]] = {
        "not approved": [] if approved else [f"the spec is {manifest.status.value}"],
        "no criteria": [] if cells else ["the spec has none"],
        "not in the approved spec": [],
        "stale": [],
        "not validated": [],
        "proven on another commit": [],
        "waiting for a person": [],
    }
    for cid in own_criteria(task, list(status)):
        own = (proof or {}).get(cid)
        verdict = own.get("verdict") if own else None
        if cid not in status or cid in reworded:
            problems["not in the approved spec"].append(cid)
        elif own["spec_version"] != current if own else status[cid] is CellStatus.STALE:
            problems["stale"].append(cid)  # the spec changed after the proof
        elif verdict == "waiting_for_person":
            problems["waiting for a person"] += [] if person_ok else [cid]
        elif own is None and status[cid] is CellStatus.VALIDATED:
            problems["proven on another commit"].append(cid)
        elif verdict != "proven":
            problems["not validated"].append(cid)
    validated, source = _verdict("spec_rollup", problems)
    if unowned:  # reported, never skipped in silence; the spec dashboard shows it uncovered
        source += f"; carried by no task: {', '.join(unowned)}"
    return validated, source


def _merge_guard(factory: sessionmaker[Session], req: GuardInputsRequest) -> GuardInputs:
    """CI on the agent's head commit and the spec's validation, read by SCF (#280).

    A caller's payload never decides these. Unreadable CI is not green: the person
    re-applies the approval (``gates/pr/sync``), which reads CI again.
    """
    with factory() as session:
        run = _owned_run(session, req.workflow_run_id, req.workspace_id)
        task = session.get(Task, run.task_id)
        assert task is not None  # workflow_run.task_id is a non-null foreign key
        if resolve_task_bases(session, req.workspace_id, task):
            session.commit()
        target = AgentObjective(
            objective="merge guard", repo_targets=task.repo_targets
        ).primary_repo_target
        builder = _latest_agent_run(session, req.workflow_run_id, req.workspace_id)
        artifacts = ((builder.output or {}).get("artifacts") or {}) if builder else {}
        # The head SCF delivered to the pull request (#387), else the builder's.
        delivered = (run.context.get(PULL_REQUEST_KEY) or {}).get("head")
        head = delivered or artifacts.get("head_commit")
        # Bind the merge attestation to the head that actually earned approval.
        approval = session.scalar(
            select(ApprovalRequest)
            .where(
                ApprovalRequest.workspace_id == req.workspace_id,
                ApprovalRequest.workflow_run_id == run.id,
                ApprovalRequest.subject_type == "workflow_run",
                ApprovalRequest.gate == ApprovalGate.PR,
                ApprovalRequest.status == ApprovalStatus.APPROVED,
            )
            .order_by(ApprovalRequest.decided_at.desc())
            .limit(1)
        )
        policy_approver = (
            approval.payload.get("policy_decider")
            if approval is not None and approval.decided_by_id is None
            else None
        )
        if policy_approver and approval is not None and approval.payload.get("policy_head") != head:
            return GuardInputs(plan_required=True, ci_status_green=False, spec_validated=False)
        spec_validated, spec_source = _spec_validated(
            factory, session, task, run, *([str(head)] if head else [])
        )
    checks: list[dict[str, Any]] = []
    if target is None or not head:
        green, ci_reason = False, "ci_unreadable: the run has no repository or head commit"
    else:
        try:
            green, ci_reason, checks = commit_ci(
                target.repo,
                str(head),
                workspace_id=req.workspace_id,
                run_id=req.workflow_run_id,
                session_factory=factory,
            )
        except Exception as exc:  # an unreadable CI blocks the merge; it never fails the run
            # The host's own message names the status (for example a missing checks:read).
            logger.warning("CI could not be read for workflow run %s", req.workflow_run_id)
            green, ci_reason = False, f"ci_unreadable: {type(exc).__name__}: {exc}"[:500]
    record = {
        "head_commit": head,
        "ci_status_green": green,
        "ci_reason": ci_reason,
        # Each check run as read, for the merge-phase attestation (#394).
        "ci_checks": checks,
        "spec_validated": spec_validated,
        "spec_source": spec_source,
        "read_at": datetime.now(UTC).isoformat(),
    }
    with factory() as session:
        run = _owned_run(session, req.workflow_run_id, req.workspace_id)
        run.context = {**run.context, MERGE_GUARD_KEY: record}
        if target is not None and head:  # what CI said, signed for the same head (#394)
            AttestationService(session).attest_pull_request(
                req.workflow_run_id,
                repository=target.repo,
                head_commit=str(head),
                phase="merge",
                policy_approver=policy_approver,
            )
        session.commit()
    return GuardInputs(plan_required=True, ci_status_green=green, spec_validated=spec_validated)


def _group_merge_guard(factory: sessionmaker[Session], req: GuardInputsRequest) -> GuardInputs:
    """:func:`_merge_guard` for a run over several repositories (#381).

    CI is read on the head of each changed repository, and the gate opens only when
    ``MultiRepoMergeGate`` finds every one of them ready.
    """
    with factory() as session:
        run = _owned_run(session, req.workflow_run_id, req.workspace_id)
        task = session.get(Task, run.task_id)
        assert task is not None  # workflow_run.task_id is a non-null foreign key
        targets, context = list(task.repo_targets), dict(run.context)
        heads = {repo: r["head"] for repo, r in revision_branches(context).items()}
        builder = _latest_agent_run(session, req.workflow_run_id, req.workspace_id)
        artifacts = ((builder.output or {}).get("artifacts") or {}) if builder else {}
        # A repository the run left unchanged has no pull request, but may prove a criterion.
        unchanged = [
            e["head_commit"]
            for e in artifacts.get(REPOSITORIES_KEY) or []
            if not e["changed"] and e["repo"] not in heads
        ]
        spec_validated, spec_source = _spec_validated(
            factory, session, task, run, *heads.values(), *unchanged
        )
    read: dict[str, dict[str, Any]] = {}
    for repo, head in heads.items():
        checks: list[dict[str, Any]] = []
        try:
            green, ci_reason, checks = commit_ci(
                repo,
                head,
                workspace_id=req.workspace_id,
                run_id=req.workflow_run_id,
                session_factory=factory,
            )
        except Exception as exc:  # as for one repository: it blocks, and never fails the run
            logger.warning("CI could not be read for workflow run %s", req.workflow_run_id)
            green, ci_reason = False, f"ci_unreadable: {type(exc).__name__}: {exc}"[:500]
        read[repo] = {
            "repository": repo,
            "head_commit": head,
            "ci_status_green": green,
            "ci_reason": ci_reason,
            "ci_checks": checks,
        }
    ci = {repo: r["ci_status_green"] for repo, r in read.items()}
    ready, blocking = group_readiness(targets, context, heads, ci, spec_validated=spec_validated)
    primary = repository_target(targets, None)
    own = read.get(primary.repo if primary else "", {})
    with factory() as session:
        run = _owned_run(session, req.workflow_run_id, req.workspace_id)
        record = {
            "head_commit": own.get("head_commit"),
            "ci_status_green": bool(ci) and all(ci.values()),
            "ci_reason": "; ".join(f"{repo}: {r['ci_reason']}" for repo, r in read.items()),
            "ci_checks": own.get("ci_checks", []),
            "spec_validated": spec_validated,
            "spec_source": spec_source,
            "read_at": datetime.now(UTC).isoformat(),
            "repositories": [{**r, "spec_validated": spec_validated} for r in read.values()],
            "blocking": blocking,
        }
        run.context = {**run.context, MERGE_GUARD_KEY: record}
        attestations = AttestationService(session)
        for repo, head in heads.items():
            attestations.attest_pull_request(
                req.workflow_run_id, repository=repo, head_commit=head, phase="merge"
            )
        session.commit()
    return GuardInputs(plan_required=True, ci_status_green=ready, spec_validated=spec_validated)


def _read_preconditions(
    factory: sessionmaker[Session], run_id: uuid.UUID, workspace_id: uuid.UUID
) -> tuple[dict[str, bool], dict[str, Any]]:
    """The run's execute preconditions, and what its context records of them."""
    with factory() as session:
        run = _owned_run(session, run_id, workspace_id)
        task = session.get(Task, run.task_id)
        profiles = set(
            session.scalars(
                select(SkillProfile.name).where(SkillProfile.workspace_id == workspace_id)
            )
        )
        syncs = select(KnowledgeSyncRun.id).where(
            KnowledgeSyncRun.knowledge_source_id == KnowledgeSource.id
        )
        still_open = KnowledgeSyncRun.status.in_((RunStatus.PENDING, RunStatus.RUNNING))
        # A source that cannot sync does not hold the run: it may never be able to (#830).
        failed = and_(
            syncs.where(KnowledgeSyncRun.status == RunStatus.FAILED).exists(),
            ~syncs.where(still_open).exists(),
        )
        sources = session.execute(
            select(KnowledgeSource.name, KnowledgeSource.last_synced_at, failed)
            .where(KnowledgeSource.workspace_id == workspace_id)
            .order_by(KnowledgeSource.name)
        ).all()
        never_synced = [(name, failed) for name, at, failed in sources if at is None]
        if task is not None and resolve_task_bases(session, workspace_id, task):
            session.commit()  # the base every later step of the run uses (#681)
        targets = task.repo_targets if task is not None else []
        skill_profile = task.skill_profile if task is not None else None
        target = AgentObjective(objective="guard inputs", repo_targets=targets).primary_repo_target
        every = [RepoTarget.model_validate(t) for t in targets]  # a run may change several (#381)
        connected = target is not None and all(
            repo_connected(session, workspace_id, t.repo) for t in every
        )
    held = (_policy_held(workspace_id, t.repo, t.base_branch, run_id) for t in every)
    policy_held = (
        next((reason for reason in held if reason is not None), None)
        if connected
        else "repository_not_connected"
    )
    preconditions = {
        "repo_target_set": connected,
        "policy_loaded": policy_held is None,
        "skill_profile_set": not profiles or skill_profile in profiles,
        "knowledge_synced": all(failed for _, failed in never_synced),
    }
    not_in_use = [
        name
        for name, configured in (
            ("skill_profile_set", profiles),
            ("knowledge_synced", sources),
        )
        if not configured
    ]
    return preconditions, {
        NOT_IN_USE_KEY: not_in_use,
        KNOWLEDGE_FAILED_KEY: [name for name, failed in never_synced if failed],
        POLICY_HELD_KEY: policy_held,
        PRECONDITIONS_UNMET_KEY: [name for name, met in preconditions.items() if not met],
    }


def _record_on_run(
    factory: sessionmaker[Session],
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    recorded: dict[str, Any],
) -> None:
    with factory() as session:
        run = _owned_run(session, run_id, workspace_id)
        if any(key not in run.context or run.context[key] != v for key, v in recorded.items()):
            run.context = {**run.context, **recorded}
            session.commit()


def _needs_inline(repo_targets: Sequence[Any]) -> str | None:
    """Why a run over ``repo_targets`` cannot run on the configured executor, if it cannot."""
    executor = configured_executor()
    if executor == INLINE or len(repo_targets) < 2:
        return None
    # shortcut: a unit is given one repository's mirror and hands back one branch; give it
    # each repository's when runs over several (#381) have to leave the worker.
    return f"a run over several repositories needs SCF_RUN_EXECUTOR=inline, not {executor}"


def _admission_gaps(factory: sessionmaker[Session], req: GuardInputsRequest) -> list[Gap]:
    """What the run's repository lacks; none when no connected target can be read."""
    with factory() as session:
        run = _owned_run(session, req.workflow_run_id, req.workspace_id)
        task = session.get(Task, run.task_id)
        if task is None:
            return []
        if resolve_task_bases(session, req.workspace_id, task):
            session.commit()  # the base every later step of the run uses (#681)
        try:
            targets, _ = merge_plan(task.repo_targets)
        except WorkflowError as exc:  # before anything is cloned (#381)
            return [{"code": "repository_plan_invalid", "detail": str(exc)}]
        if refused := _needs_inline(targets):
            return [{"code": "needs_inline_executor", "detail": refused}]
        repos = [t.repo for t in targets]
        if not repos or not all(repo_connected(session, req.workspace_id, r) for r in repos):
            return []  # the execute guard waits for one
        if several_code_hosts(session, req.workspace_id, repos):
            detail = "the task's repositories are on more than one code host"
            return [{"code": "repository_plan_invalid", "detail": detail}]
        project_id = task.project_id
    gaps: list[Gap] = []
    for target in targets:
        for gap in readiness_gaps(
            factory,
            workspace_id=req.workspace_id,
            repo=target.repo,
            base=target.base_branch,
            project_id=project_id,
            run_id=req.workflow_run_id,
        ):
            if len(targets) > 1 and gap["code"] in REPOSITORY_GAPS:
                gap = {**gap, "detail": f"{target.repo}: {gap['detail']}"}
            gaps += [gap] if gap not in gaps else []
    return gaps


def guard_inputs_service(factory: sessionmaker[Session]) -> GuardInputsFn:
    """The execute preconditions, read from stored data (#250, owner decisions 2026-11-15).

    A repository target on the task is always required, connected to the workspace
    (the check the API makes before a run), and so is a policy that loads and declares
    a check command (#272); an unconnected target is not fetched, and the workflow waits
    at the guard. A skill profile and a knowledge sync are required only once the
    workspace has configured one; a source whose syncs fail does not count (#830). The
    run records which of the two were not in use, which sources failed, which
    preconditions are unmet and why the policy does not load, so that whoever waits on
    it is told (#793). ``plan`` keeps the plan gate, unless there is no plan and the
    spec's approver was told so (``plan_gate_skip``). ``admission``, the run's first
    step, reads what its repository lacks (#609).
    """

    def load(req: GuardInputsRequest) -> GuardInputs:
        if req.phase == "merge":
            with factory() as session:
                run = _owned_run(session, req.workflow_run_id, req.workspace_id)
                task = session.get(Task, run.task_id)
                several = task is not None and len(task.repo_targets or []) > 1
            return (_group_merge_guard if several else _merge_guard)(factory, req)
        if req.phase == "admission":
            return GuardInputs(gaps=_admission_gaps(factory, req))
        if req.phase != "execute":
            with factory() as session:
                run = _owned_run(session, req.workflow_run_id, req.workspace_id)
                task = session.get(Task, run.task_id)
                skip = plan_gate_skip(session, run, task) if task is not None else None
                session.commit()
            return GuardInputs(plan_required=True, plan_skip=skip)
        preconditions, recorded = _read_preconditions(
            factory, req.workflow_run_id, req.workspace_id
        )
        _record_on_run(factory, req.workflow_run_id, req.workspace_id, recorded)
        return GuardInputs(plan_required=True, preconditions=preconditions)

    return load


def _workflow_result(agent_run_id: uuid.UUID, result: AgentRunResult) -> AgentRunResultDTO:
    """The agent result the workflow routes on: ``succeeded``, or ``failed`` with why."""
    succeeded = result.status == ResultStatus.SUCCEEDED
    return AgentRunResultDTO(
        agent_run_id=agent_run_id,
        status="succeeded" if succeeded else "failed",
        # No confidence claimed is not low confidence: the runtime's own rule.
        confidence=1.0 if result.confidence is None else result.confidence,
        needs_human_reason=None
        if succeeded
        else (result.error or result.stop_detail or result.status.value),
        branch_name=result.artifacts.get("branch"),
        head_commit_sha=result.artifacts.get("head_commit"),
        stop_reason=None if succeeded or result.stop_reason is None else result.stop_reason.value,
    )


def _kept_objective(context: dict[str, Any]) -> AgentObjective | None:
    """The objective a run was started with (issue dispatch keeps one), if any.

    Server-owned and tracker keys are stripped from its context, as at every other
    entry point: only SCF sets those, here from the run itself.
    """
    raw = (context.get("trigger") or {}).get("objective")
    if not raw:
        return None
    kept = AgentObjective.model_validate(raw)
    own = {k: v for k, v in kept.context.items() if k not in STRIPPED_CONTEXT}
    return kept.model_copy(update={"context": own})


def agent_run_service(factory: sessionmaker[Session]) -> RunAgentFn:
    """Run the task's agent for a workflow run in a per-run worktree (#250).

    The agent run's id derives from the workflow run and the activity's idempotency
    key, so a repeated call finds the row the first created and returns its recorded
    result instead of running the agent again. The branch is not pushed: the workflow
    opens the pull request in its own activity, after its checks.
    """

    def run(inp: RunAgentInput) -> AgentRunResultDTO:
        executor = configured_executor()
        if inp.station_visit_id is not None:
            if executor != INLINE:
                # shortcut: a unit works on its own clone, and a line's stations share the
                # worker's worktree; launch one per station when a unit can take that branch.
                raise ApplicationError(
                    f"a line's agent station needs SCF_RUN_EXECUTOR=inline, not {executor}",
                    type="ActivityNotConfigured",
                    non_retryable=True,
                )
            return run_station_agent(factory, inp, _owned_run)
        agent_run_id = uuid.uuid5(inp.workflow_run_id, inp.idempotency_key)
        with factory() as session:
            workflow_run = _owned_run(session, inp.workflow_run_id, inp.workspace_id)
            row = session.get(AgentRun, agent_run_id)
            external = (workflow_run.context.get("trigger") or {}).get(
                EXECUTION_TARGET_KEY
            ) == EXTERNAL_RUNNER
            if row is not None:
                if external and row.completed_at is None:
                    return AgentRunResultDTO(agent_run_id=agent_run_id, status="parked")
                recorded = AgentRunResult.model_validate(row.output or {})
                if (
                    external
                    and recorded.status == ResultStatus.SUCCEEDED
                    and not recorded.artifacts.get("head_commit")
                ):
                    recorded.status = ResultStatus.FAILED
                    recorded.error = "the external runner handed in no change"
                if recorded.status == ResultStatus.PENDING:  # an earlier call never finished
                    recorded.status, recorded.error = ResultStatus.FAILED, "run did not finish"
                return _workflow_result(agent_run_id, recorded)
            task = session.get(Task, workflow_run.task_id)
            assert task is not None  # workflow_run.task_id is a non-null foreign key
            if resolve_task_bases(session, inp.workspace_id, task):
                session.commit()
            kept = _kept_objective(workflow_run.context)
            target = AgentObjective(
                objective=task.title, repo_targets=task.repo_targets
            ).primary_repo_target
            if task.execution_mode == ExecutionMode.SUPERVISED_MULTI_AGENT:
                # The supervisor runs only on the Celery path; refuse rather than run one agent.
                raise ApplicationError(
                    f"task {task.id} runs supervised multi-agent, which scf.run_agent "
                    "does not support yet (ADR-0007)",
                    type="ExecutionModeNotSupported",
                    non_retryable=True,
                )
            if external and (ignored := runner_ignores(task)):
                raise ApplicationError(
                    f"task {task.id} sets {', '.join(ignored)}, which an external runner ignores",
                    type="RunnerSettingsNotSupported",
                    non_retryable=True,
                )
            if refused := _needs_inline(task.repo_targets or []):
                raise ApplicationError(refused, type="ActivityNotConfigured", non_retryable=True)
            for repo in target_repos(task.repo_targets):
                if not repo_connected(session, inp.workspace_id, repo):
                    raise ApplicationError(
                        f"{repo} is not connected to workspace {inp.workspace_id}",
                        type="RepoNotConnected",
                        non_retryable=True,
                    )
            claim_repositories(session, workflow_run, task)  # one repository: a no-op (#381)
            objective = objective_for_task(
                task, agent_run_id=agent_run_id, repo_full_name=target.repo if target else None
            )
            if kept is not None:
                # The run keeps the text built from the re-fetched issue (#171). The
                # task still sets what the agent may do and where: its allowed and
                # restricted actions and its repository.
                objective = objective.model_copy(
                    update={
                        "key": kept.key or objective.key,
                        "objective": kept.objective,
                        "description": kept.description,
                        "acceptance_criteria": kept.acceptance_criteria,
                        "context": {**kept.context, **objective.context},
                    }
                )
            objective.context["workflow_run_id"] = str(inp.workflow_run_id)
            source = (workflow_run.context.get("trigger") or {}).get("source_label")
            if kept is not None and source:
                # Issue text is untrusted (ADR-0014): the prompt fences it under its source.
                objective.context["source"] = source
            try:
                objective.context["approved_plan"] = approved_plan(session, workflow_run)  # #821
            except PlanChanged as exc:
                raise ApplicationError(str(exc), type="PlanChanged", non_retryable=True) from exc
            failing = _failing_checks(workflow_run.context, inp.attempt)
            if failing:
                # The builder's next attempt sees what failed last time (#172).
                objective.context["failing_checks"] = failing
            checked = _last_attempts(workflow_run.context, inp.attempt)
            held_out = next((a[HELD_OUT_KEY] for a in checked if a.get(HELD_OUT_KEY)), None)
            if held_out and held_out.get("failed"):
                # Of the held-out scenarios, only how many failed (#286).
                objective.context["held_out_failed"] = held_out["failed"]
            asked = workflow_run.context.get(CLARIFICATIONS_KEY) or []
            answered = [c for c in asked if c["answer"]]
            if answered:
                # What an earlier attempt asked, and what the clarifier found (#625).
                objective.context[CLARIFICATIONS_KEY] = [
                    {k: c[k] for k in ("question", "answer", "source")} for c in answered
                ]
            if inp.review is not None:
                # A revision (#387): the review as data, on the pull request's branch.
                objective.context["requested_changes"] = inp.review
                opened = workflow_run.context.get(PULL_REQUEST_KEY) or {}
                if opened.get("branch") and opened.get("head"):
                    objective.context[REVISION_BRANCH_KEY] = {
                        "branch": opened["branch"],
                        "head": opened["head"],
                    }
                if several := revision_branches(workflow_run.context):
                    objective.context[REVISION_BRANCHES_KEY] = several
            if not external and (failing or objective.context.get("held_out_failed")):
                # The next attempt builds on the commits whose checks failed (#1071). An
                # external runner cannot: SCF pushed them nowhere the runner can fetch.
                built = _attempt_agent_run(
                    session, inp.workflow_run_id, inp.workspace_id, checked[0]["attempt"]
                )
                _continue_attempt(objective, built, checked)
            supplied = None
            if not external:  # a lease sends the context to a machine SCF does not run
                supplied = supply_knowledge(
                    factory, inp.workspace_id, target.repo if target else None, objective
                )
                objective.context["knowledge"] = supplied.items
                objective.context["knowledge_status"] = supplied.status
            session.add(
                AgentRun(
                    id=agent_run_id,
                    workspace_id=inp.workspace_id,
                    workflow_run_id=inp.workflow_run_id,
                    task_id=task.id,
                    skill_profile=task.skill_profile,
                    inputs=objective.model_dump(mode="json"),
                    status=RunStatus.PENDING,
                    # The independent reviewer must be of another family (#173). SCF does
                    # not know the model an external runner uses.
                    model=None if external else configured_model(),
                    context_refs=supplied.refs if supplied else [],
                )
            )
            if external:
                assert target is not None  # only a run with a repository is governed
                session.flush()
                started_by = str(workflow_run.context["trigger"]["started_by"])
                session.add(
                    ExternalRun(
                        workspace_id=inp.workspace_id,
                        agent_run_id=agent_run_id,
                        started_by=uuid.UUID(started_by.removeprefix("user:")),
                        repo=target.repo,
                    )
                )
            session.commit()
        if external:
            prepare_external_run(agent_run_id)
            return AgentRunResultDTO(agent_run_id=agent_run_id, status="parked")
        if executor != INLINE:  # the run's own unit runs the loop (#240)
            return _workflow_result(agent_run_id, run_in_unit(objective, executor))
        result, _ = run_agent_objective(objective, deliver=False)
        with factory() as session:
            record_workspaces(session, inp.workspace_id, agent_run_id, result)
            session.commit()
        return _workflow_result(agent_run_id, result)

    return run


def factory_gate_service(factory: sessionmaker[Session]) -> FactoryPausedFn:
    """``scf.factory_gate``: whether a run must wait where it is (#610)."""

    def paused(inp: FactoryGateInput) -> bool:
        with factory() as session:
            run = _owned_run(session, inp.workflow_run_id, inp.workspace_id)
            task = session.get(Task, run.task_id)
            repos = target_repos(task.repo_targets) if task is not None else []
            return bool(pauses_in_force(session, inp.workspace_id, repos))

    return paused


def notify_service(factory: sessionmaker[Session]) -> NotifyFn:
    """Record that the workflow paused the run for a person (#250).

    The pause is a ``thread.state`` event (``awaiting_input``) on the workflow run's
    latest agent run, once per idempotency key. With no agent run there is nowhere
    to record it, so the activity reports ``False`` rather than an effect it did not
    perform.
    """

    def notify(inp: NotifyInput) -> bool:
        with factory() as session:
            _owned_run(session, inp.workflow_run_id, inp.workspace_id)
            builder = _latest_agent_run(session, inp.workflow_run_id, inp.workspace_id)
            if builder is None:
                return False
            agent_run_id = builder.id
            recorded = session.scalars(
                select(AgentRunEvent.payload).where(
                    AgentRunEvent.run_id == agent_run_id,
                    AgentRunEvent.type == RunEventType.THREAD_STATE.value,
                )
            )
            if any(p.get("idempotency_key") == inp.idempotency_key for p in recorded):
                return True  # a retry of a pause already recorded
        sink = RunEventSink(
            agent_run_id, inp.workspace_id, session_factory=factory, redact=redact_text
        )
        return sink.emit(
            RunEventDraft(
                type=RunEventType.THREAD_STATE,
                summary=inp.reason,
                payload={
                    "state": "awaiting_input",
                    "kind": inp.kind,
                    "idempotency_key": inp.idempotency_key,
                },
            )
        )

    return notify


def _latest_agent_run(
    session: Session, workflow_run_id: uuid.UUID, workspace_id: uuid.UUID
) -> AgentRun | None:
    """The builder's latest run: a reviewer's (#173) or verifier's (#258) holds no commit."""
    return session.scalars(
        select(AgentRun)
        .where(
            AgentRun.workflow_run_id == workflow_run_id,
            AgentRun.workspace_id == workspace_id,
            AgentRun.role.notin_((REVIEWER_ROLE, VERIFIER_ROLE)),
        )
        .order_by(AgentRun.created_at.desc())
        .limit(1)
    ).first()


def _attempt_agent_run(
    session: Session, workflow_run_id: uuid.UUID, workspace_id: uuid.UUID, attempt: int | None
) -> AgentRun | None:
    """The builder run of ``attempt``, else the latest one.

    ``scf.run_agent`` keys each attempt's run by its idempotency key, so the run is
    found exactly. "Latest" orders by ``created_at``, which ties when two attempts
    start in the same clock tick (SQLite keeps seconds): a revision (#387) must check
    and deliver its own commit, never an earlier attempt's.
    """
    if attempt is not None:
        key = f"{workflow_run_id}:run_agent:{attempt}"
        row = session.get(AgentRun, uuid.uuid5(workflow_run_id, key))
        if row is not None and row.workspace_id == workspace_id:
            return row
    return _latest_agent_run(session, workflow_run_id, workspace_id)


def run_checks_service(
    factory: sessionmaker[Session],
    *,
    reviewer: Callable[[str], ModelClient] = reviewer_client,
    adversary: Callable[[str], ModelClient] = reviewer_client,
    verifier: Callable[[str], ModelClient] = reviewer_client,
    registry: RegistryClient | None = None,
    advisories: AdvisorySource | None = None,
    risk: RiskReader | None = None,
) -> RunChecksFn:
    """Run the repository's declared checks on the agent's commit (#251).

    The commit is the head the attempt's agent run recorded, so a retry checks the same
    code even if the run branch moved. The commands come from the ``.scf/policy.yaml``
    the agent run read: its base branch at the commit it pinned (#681), so an agent
    cannot change its own checks. A repository that declares none fails. Beside them
    run the gates on the diff (#187): ``secret_scan``, ``dependency_check`` (asking
    ``registry``, PyPI and npm by default, about added dependencies, and ``advisories``,
    OSV by default, about their known vulnerabilities) and ``sast``. A
    task's spec that cannot be read fails the check ``spec_readable`` (#820).
    When they pass and the task has acceptance criteria, each criterion is proven on
    the change from the builder's map (#384): the check ``criterion_proof``. When that
    passes, a verifier of another model family audits each proven criterion's tests
    (#399): the check ``criterion_audit``.

    When every check passes, an independent reviewer judges the change (#173): its
    verdict is the check ``independent_review``. When it approves, an adversary
    attacks the change (#283): its verdict is the check ``red_team``. With no
    reviewer or adversary it can use, the result asks the workflow to pause for a
    person instead; so does a scan the change's enforced risk class requires and
    the workspace turned off (#194, read through ``risk``). When all of that passes,
    the run's approved held-out scenarios run on the change (#286): the check
    ``held_out_scenarios``.
    """

    def run(inp: RunChecksInput) -> ChecksResult:
        with factory() as session:
            workflow_run = _owned_run(session, inp.workflow_run_id, inp.workspace_id)
            agent_run = _attempt_agent_run(
                session, inp.workflow_run_id, inp.workspace_id, inp.attempt
            )
            artifacts = ((agent_run.output or {}).get("artifacts") or {}) if agent_run else {}
            head = artifacts.get("head_commit")
            task = session.get(Task, workflow_run.task_id)
            assert task is not None  # workflow_run.task_id is a non-null foreign key
            if resolve_task_bases(session, inp.workspace_id, task):
                session.commit()
            targets, allowed_paths = task.repo_targets, list(task.allowed_paths or [])
            builders = builder_models(session, agent_run) if agent_run is not None else []
        if inp.repository is None and (repos := repositories_to_check(agent_run)):
            return check_each(factory, inp, repos, run)
        if agent_run is not None and inp.repository is not None:
            agent_run = repository_view(agent_run, inp.repository)
            artifacts = (agent_run.output or {})["artifacts"]
            head = artifacts.get("head_commit")
        if agent_run is None or not head:
            raise ApplicationError(
                f"workflow run {inp.workflow_run_id} has no agent run with a commit to check",
                type="AgentRunNotFound",
                non_retryable=True,
            )
        if agent_run.model is None:
            # The family rules of the reviewers below need a model, and only the runner can
            # name the one it used (#262). Never stored: SCF did not see it.
            agent_run.model = (artifacts.get(RUNNER_REPORT_KEY) or {}).get("model")
        target = repository_target(targets, inp.repository)
        assert target is not None  # the agent run resolved this repository
        reviewer_, adversary_, verifier_ = (
            metered_check_client(
                make,
                factory,
                workspace_id=inp.workspace_id,
                workflow_run_id=inp.workflow_run_id,
                task=task,
                repository=target.repo,
                role=role,
                builders=builders,
                agent_run_id=agent_run.id,
            )
            for make, role in (
                (reviewer, REVIEWER),
                (adversary, ADVERSARY),
                (verifier, REVIEWER),
            )
        )
        objective = AgentObjective(
            objective="checks",
            context={
                "repo_full_name": target.repo,
                "workspace_id": str(inp.workspace_id),
                "workflow_run_id": str(inp.workflow_run_id),
            },
        )
        mirror = Path(str(resolve_run_repository(objective).context["repo_path"]))
        try:
            # An agent run from before #681 recorded no policy commit: its base branch, then.
            policy = policy_at(mirror, str(artifacts.get(POLICY_COMMIT_KEY) or target.base_branch))
        except (ValueError, yaml.YAMLError):
            policy = None  # an unreadable policy declares no command: the checks fail
        runs = run_declared_checks(
            mirror,
            str(head),
            policy,
            base=target.base_branch,
            run_id=agent_run.id,
            workspace_id=inp.workspace_id,
            deadline=activity_deadline(),
        )
        gates_pause: str | None = None  # a gate the worker could not run asks a person
        facts: dict[str, Any] = {}  # what the gates found beyond pass or fail
        bound: dict[str, dict[str, Any]] = {}  # what each check SCF ran is bound to (#394)
        sandbox: dict[str, Any] = {}
        if runs and policy is not None:  # none declared still fails as no_checks_declared
            sandbox = _sandbox_facts(
                mirror, policy, run_id=agent_run.id, workspace_id=inp.workspace_id
            )
            bound = {
                name: {**sandbox, "command_sha256": _sha256(command)}
                for name, command in policy.commands.items()
            }
            if policy.setup is not None:
                bound[SETUP_CHECK] = {**sandbox, "command_sha256": _sha256(policy.setup.command)}
            gates, gates_pause, facts = diff_gate_checks(
                mirror,
                base=target.base_branch,
                head=str(head),
                policy=policy,
                registry=registry or PublicRegistry(),
                advisories=advisories or advisory_source(),
                allowed_paths=allowed_paths,
            )
            rules = policy.diff_gates.model_dump(mode="json")
            # A gate on the diff runs in the worker, not in a sandbox: its rules are its command.
            bound |= {
                g.id: {"command_sha256": _sha256(canonical_json({"gate": g.id, "rules": rules}))}
                for g in gates
            }
            runs += gates
            # #404: a change to user-facing paths runs the declared journeys; one that
            # skips them records why, never as a pass.
            skipped = e2e_not_run_reason(mirror, target.base_branch, str(head), policy)
            if skipped is None:
                runs.append(
                    run_e2e_check(
                        mirror,
                        str(head),
                        policy,
                        base=target.base_branch,
                        run_id=agent_run.id,
                        workspace_id=inp.workspace_id,
                    )
                )
            facts = {**facts, E2E_CHECK: skipped or "ran"}
        if runs and task.spec_id is not None:
            try:
                with factory() as session:
                    _, facts["spec_version"] = read_spec(session, inp.workspace_id, task.spec_id)
            except Exception as exc:  # never a crash: the run says its spec is the problem
                logger.warning("the spec of workflow run %s could not be read", inp.workflow_run_id)
                runs.append(
                    CheckRun(
                        id=SPEC_CHECK,
                        exit_code=1,
                        timed_out=False,
                        started_at=datetime.now(UTC),
                        duration_ms=0,
                        output_tail=f"spec_unreadable: {type(exc).__name__}: {exc}"[:500],
                    )
                )
        if not runs or not all(r.passed for r in runs):
            _record_checks(factory, inp, head=str(head), runs=runs, facts=facts, bound=bound)
            results = {r.id: r.passed for r in runs} or dict(NO_DECLARED_CHECKS)
            return ChecksResult(results=results, pause_reason=gates_pause)
        proof, criteria, proof_pause = _criterion_proof(
            inp,
            mirror=mirror,
            base=target.base_branch,
            head=str(head),
            builder=agent_run,
            policy=policy,
            runs=runs,
        )
        if proof is not None and policy is not None and policy.tests_command:
            runs.append(proof)
            bound[CRITERION_PROOF_CHECK] = {
                **sandbox,
                "command_sha256": _sha256(policy.tests_command),
            }
        if criteria and proof_pause is None and all(r.passed for r in runs):
            audit, proof_pause = audit_criteria(
                factory,
                inp,
                mirror=mirror,
                head=str(head),
                builder=agent_run,
                project_id=task.project_id,
                criteria=criteria,
                verifier=verifier_,
            )
            runs += [audit] if audit is not None else []
        if proof_pause is not None or not all(r.passed for r in runs):
            _record_checks(
                factory,
                inp,
                head=str(head),
                runs=runs,
                criteria=criteria,
                facts=facts,
                bound=bound,
            )
            return ChecksResult(results={r.id: r.passed for r in runs}, pause_reason=proof_pause)
        record = partial(
            _record_checks,
            factory,
            inp,
            head=str(head),
            criteria=criteria,
            facts=facts,
            bound=bound,
        )
        if not artifacts.get("changed", True):
            record(runs=runs)  # left unchanged (#381): there is no diff to review or attack
            return ChecksResult(results={r.id: r.passed for r in runs}, pause_reason=None)
        if policy is not None:  # advice for the reviewer (#401): never one of the checks
            facts[MUTATION_KEY] = mutation_facts(
                mirror,
                base=target.base_branch,
                head=str(head),
                policy=policy,
                run_id=agent_run.id,
                workspace_id=inp.workspace_id,
            )
        read_first = [
            (_INSTRUCTIONS_WHY, facts.get(INSTRUCTION_FILES_KEY) or []),
            (_TESTS_MODIFIED_WHY, facts.get(TESTS_MODIFIED_KEY) or []),
        ]
        try:
            review, pause = _independent_review(
                factory,
                inp,
                mirror=mirror,
                base=target.base_branch,
                head=str(head),
                builder=agent_run,
                project_id=task.project_id,
                reviewer=reviewer_,
                read_first=read_first,
                survivors=(facts.get(MUTATION_KEY) or {}).get("survivors") or [],
            )
        except ReviewerRefused as refused:
            record(runs=runs)
            _record_review(factory, inp, {"refused": refused.reason, "detail": str(refused)})
            return ChecksResult(results={r.id: r.passed for r in runs}, pause_reason=refused.reason)
        runs = [*runs, review]
        if review.passed:
            scan, pause = _red_team(
                factory,
                inp,
                mirror=mirror,
                base=target.base_branch,
                head=str(head),
                builder=agent_run,
                task=task,
                policy=policy,
                adversary=adversary_,
                risk=risk,
            )
            runs += [scan] if scan is not None else []
        held_out: dict[str, Any] | None = None
        # A scenario is a file and command in the task's own repository, the primary.
        if pause is None and all(r.passed for r in runs) and artifacts.get("role") in _OWN_ROLES:
            hidden, held_out, pause, commands = _held_out(
                factory,
                inp,
                mirror=mirror,
                base=target.base_branch,
                head=str(head),
                builder=agent_run,
                task=task,
                policy=policy,
            )
            runs += [hidden] if hidden is not None else []
            bound[HELD_OUT_CHECK] = {**sandbox, "command_sha256": _sha256("\n".join(commands))}
        record(runs=runs, held_out=held_out)
        return ChecksResult(results={r.id: r.passed for r in runs}, pause_reason=pause)

    return run


def _named(paths: list[str]) -> str:
    """The first ten of ``paths``, and how many more."""
    return ", ".join(paths[:10]) + (f" and {len(paths) - 10} more" if len(paths) > 10 else "")


def _criterion_proof(
    inp: RunChecksInput,
    *,
    mirror: Path,
    base: str,
    head: str,
    builder: AgentRun,
    policy: Policy | None,
    runs: list[CheckRun],
) -> tuple[CheckRun | None, list[dict[str, Any]] | None, str | None]:
    """Prove each of the task's acceptance criteria on the head commit, as one check (#384).

    Returns the check ``criterion_proof`` (none when the task has no criteria), each
    criterion's result as the attempt records it, and the reason to pause for a
    person, if any: ``no_tests_command`` when the run's policy declares no
    ``tests_command``, ``could_not_verify`` when a mapped test would run and the change
    touches a file that hooks into the test run. ``runs`` are the checks that ran on
    the head in this run.
    """
    criteria = [str(c.get("id")) for c in (builder.inputs or {}).get("acceptance_criteria") or []]
    if not criteria:
        return None, None, None
    if policy is None or not policy.tests_command:
        return None, None, NO_TESTS_COMMAND
    proof_map = ((builder.output or {}).get("artifacts") or {}).get("criterion_proof")
    runs_tests = isinstance(proof_map, dict) and any(
        isinstance(e, dict) and e.get("kind", "change") in ("change", "keep")
        for e in proof_map.values()
    )
    hooks = changed_test_hooks(mirror, base, head, [policy.tests_command]) if runs_tests else []
    if hooks:  # a hook could make any mapped test pass or fail
        return None, None, f"could_not_verify: {_named(hooks)}"
    started_at = datetime.now(UTC)
    results = prove_criteria(
        mirror,
        base=base,
        head=head,
        criteria=criteria,
        proof_map=proof_map,
        policy=policy,
        passed_checks=[r.id for r in runs if r.passed],
        run_id=builder.id,
        workspace_id=inp.workspace_id,
    )
    unproven = any(r.verdict == UNPROVEN for r in results)
    return (
        CheckRun(
            id=CRITERION_PROOF_CHECK,
            exit_code=1 if unproven else 0,
            timed_out=False,
            started_at=started_at,
            duration_ms=int((datetime.now(UTC) - started_at).total_seconds() * 1000),
            output_tail=proof_summary(results),
        ),
        [asdict(r) for r in results],
        None,
    )


def _held_out(
    factory: sessionmaker[Session],
    inp: RunChecksInput,
    *,
    mirror: Path,
    base: str,
    head: str,
    builder: AgentRun,
    task: Task,
    policy: Policy | None,
) -> tuple[CheckRun | None, dict[str, Any], str | None, list[str]]:
    """Run the run's approved held-out scenarios on the head commit, as one check (#286).

    Returns the check ``held_out_scenarios`` (none when no scenario ran), the counts
    the attempt records (``none_defined`` or ``none_approved`` when none is approved),
    the reason to pause for a person, if any, and the commands that ran (only their
    hash is recorded, #394). A change that touches a file hooking
    into the test run could make any scenario pass, so then none runs and the run
    pauses, naming the files; the builder is not told (sec_001). Each outcome is
    audited by scenario id (``held_out.ran``) as it finishes, never put on the run,
    whose context any reader sees.
    """
    started_at = datetime.now(UTC)
    with factory() as session:
        scenarios = scenarios_for_run(
            session,
            workspace_id=inp.workspace_id,
            task_id=task.id,
            workflow_run_id=inp.workflow_run_id,
        )
    approved = [s for s in scenarios if s.state == SCENARIO_APPROVED]
    counts = {"defined": len(scenarios), "passed": 0, "failed": 0}
    if not approved:
        verdict = "none_approved" if scenarios else "none_defined"
        return None, {"verdict": verdict, **counts}, None, []
    hooks = changed_test_hooks(mirror, base, head, [s.command for s in approved])
    if hooks:
        unverified = {"verdict": "could_not_verify", **counts}
        return None, unverified, f"{HOOKS_CHANGED}: {_named(hooks)}", []
    for scenario in approved:
        outcome = run_scenario(
            mirror,
            head,
            files=scenario.files,
            command=scenario.command,
            policy=policy,
            base=base,
            run_id=builder.id,
            workspace_id=inp.workspace_id,
        )
        counts["passed" if outcome.passed else "failed"] += 1
        with factory() as session:  # now, so a later failure in the loop cannot lose it
            record_result(
                session,
                scenario,
                workflow_run_id=inp.workflow_run_id,
                attempt=inp.attempt,
                head_commit=head,
                outcome={**asdict(outcome), "passed": outcome.passed},
            )
            session.commit()
    failed = counts["failed"]
    return (
        CheckRun(
            id=HELD_OUT_CHECK,
            exit_code=1 if failed else 0,
            timed_out=False,
            started_at=started_at,
            duration_ms=int((datetime.now(UTC) - started_at).total_seconds() * 1000),
            output_tail=f"{failed} of {len(approved)} held-out scenarios failed",
        ),
        {"verdict": "failed" if failed else "passed", **counts},
        None,
        [s.command for s in approved],
    )


def _red_team(
    factory: sessionmaker[Session],
    inp: RunChecksInput,
    *,
    mirror: Path,
    base: str,
    head: str,
    builder: AgentRun,
    task: Task,
    policy: Policy | None,
    adversary: Callable[[str], ModelClient],
    risk: RiskReader | None,
) -> tuple[CheckRun | None, str | None]:
    """Attack the change with an adversary of another model family, once per head commit.

    Returns the check ``red_team`` and the reason to pause for a person, if any. A scan
    the workspace turned off is no check and no pause; the record says ``not_run``.
    When the change's repository enforces a class that requires red-team, only a
    survived scan lets it through (#194): an unrun one pauses for a person.
    """
    started_at = datetime.now(UTC)
    with factory() as session:
        model = adversary_model(session, workspace_id=inp.workspace_id, project_id=task.project_id)
        builders = builder_models(session, builder)
        # The scan compares two models: the adversary and a builder of its family, if any.
        compared = str(builders[0] or "")
        if model and model.strip().lower() != ADVERSARY_OFF:
            try:
                model = independent_model(model, ADVERSARY, builders)
            except HomogeneousReviewerError as clash:
                compared = clash.builder_model
            except ReviewerRefused:
                compared = ""  # a family nobody knows: the scan says so

        def scan(_: RedTeamInput) -> RedTeamResult:
            session.commit()  # hold no transaction open while the adversary runs
            return attack_change(
                mirror,
                base=base,
                head=head,
                criteria=list((builder.inputs or {}).get("acceptance_criteria") or []),
                builder_model=compared,
                adversary=model,
                client=adversary,
                policy=policy,
                run_id=builder.id,
                workspace_id=inp.workspace_id,
            )

        row, _ = ensure_red_team_verdict(
            session,
            inp.workspace_id,
            workflow_run_id=inp.workflow_run_id,
            task_id=task.id,
            phase="pr",
            red_team_fn=scan,
            head_commit=head,
        )
        session.commit()
        verdict, kind, evidence = row.verdict, row.kind, dict(row.evidence)
        by = row.adversary_model
    reason = str(evidence.get("reason")) if verdict == REDTEAM_NOT_RUN else None
    own = verdict != REDTEAM_BLOCKED and reason in (None, RED_TEAM_OFF)
    change = GatedChange(
        workspace_id=inp.workspace_id, commit_sha=head, workflow_run_id=inp.workflow_run_id
    )
    decided = red_team_passes(verdict, passes=own, risk=risk, change=change)  # observed
    if own and not decided:
        return None, RED_TEAM_REQUIRED
    if verdict == REDTEAM_NOT_RUN:
        return None, (None if reason == RED_TEAM_OFF else reason)
    test = evidence.get("failing_test") or {}
    violation = evidence.get("violation") or {}
    summary = f"{verdict} ({kind}) by {by}"
    if test:
        summary += f": `{test['test_cmd']}` exited {test['exit_code']} ({test['path']})"
    if violation:
        summary += f": violates {violation['criterion_id']}"
    return CheckRun(
        id=RED_TEAM_CHECK,
        exit_code=1 if verdict == REDTEAM_BLOCKED else 0,
        timed_out=False,
        started_at=started_at,
        duration_ms=int((datetime.now(UTC) - started_at).total_seconds() * 1000),
        output_tail="\n".join([summary, str(evidence.get("output") or "")]),
    ), None


def _independent_review(
    factory: sessionmaker[Session],
    inp: RunChecksInput,
    *,
    mirror: Path,
    base: str,
    head: str,
    builder: AgentRun,
    project_id: uuid.UUID,
    reviewer: Callable[[str], ModelClient],
    read_first: list[tuple[str, list[str]]],
    survivors: list[dict[str, Any]],
) -> tuple[CheckRun, str | None]:
    """Judge the change with a reviewer of another model family, as one check (#173).

    The reviewer's run is an ``agent_run`` with role ``reviewer`` on the workflow run,
    its verdict in ``output``; a retry of the same attempt reuses a recorded verdict.
    Also returns the reason to pause for a person: the reviewer doubts its own approval.
    """
    review_id = uuid.uuid5(inp.workflow_run_id, f"{inp.idempotency_key}:review")
    with factory() as session:
        row = session.get(AgentRun, review_id)
        recorded = (row.output or {}).get("verdict") if row is not None else None
        model = reviewer_model(session, workspace_id=inp.workspace_id, project_id=project_id)
        builders = builder_models(session, builder)
        model = independent_model(model, REVIEWER, builders)
    started_at = datetime.now(UTC)
    if recorded is not None:
        assert row is not None
        verdict = ReviewVerdict.model_validate(row.output)
        why = (row.output or {}).get("unsure")
    else:
        criteria = [
            f"{c.get('id')}: {c.get('text')}"
            for c in (builder.inputs or {}).get("acceptance_criteria") or []
        ]
        verdict, objective, result = review_change(
            mirror,
            base=base,
            head=head,
            criteria=criteria,
            client=reviewer(model),
            reviewer=model,
            builder_model=str(builders[0]),
            read_first=read_first,
            survivors=survivors,
        )
        refuse_silent_cli(model, result.status, result.error)
        why = doubt(result) if verdict.reason == REVIEWER_UNSURE else None
        with factory() as session:
            session.merge(
                AgentRun(
                    id=review_id,
                    workspace_id=inp.workspace_id,
                    workflow_run_id=inp.workflow_run_id,
                    task_id=builder.task_id,
                    role=REVIEWER_ROLE,
                    model=verdict.reviewer_model or model,
                    inputs=objective.model_dump(mode="json"),
                    output={
                        **verdict.model_dump(mode="json"),
                        "error": result.error,
                        "model_usage": result.artifacts.get("model_usage"),
                        **({"unsure": why} if why else {}),
                    },
                    status=RunStatus(result.status.value),
                )
            )
            session.commit()
    _record_review(
        factory,
        inp,
        {
            **verdict.model_dump(mode="json"),
            "agent_run_id": str(review_id),
            **({"unsure": why} if why else {}),
        },
    )
    approved = verdict.verdict == "approve"
    return CheckRun(
        id=INDEPENDENT_REVIEW_CHECK,
        exit_code=0 if approved else 1,
        timed_out=False,
        started_at=started_at,
        duration_ms=int((datetime.now(UTC) - started_at).total_seconds() * 1000),
        output_tail=_findings_text(verdict),
    ), (f"reviewer_unsure: {why}" if why else None)


def _findings_text(verdict: ReviewVerdict) -> str:
    """The verdict as the builder's next attempt reads it."""
    head = verdict.verdict + (f" ({verdict.reason})" if verdict.reason else "")
    if verdict.truncated:
        head += "; the reviewer saw only the start of the diff"
    lines = [f"- {f.file}:{f.line} [{f.severity}] {f.statement}" for f in verdict.findings]
    return "\n".join([head, *lines])


def _record_review(
    factory: sessionmaker[Session], inp: RunChecksInput, review: dict[str, Any]
) -> None:
    """Record one attempt's review on the run, replacing a retry of the same one."""
    entry = {
        "attempt": inp.attempt,
        **({"repository": inp.repository} if inp.repository else {}),
        **review,
    }
    with factory() as session:
        workflow_run = _owned_run(session, inp.workflow_run_id, inp.workspace_id)
        earlier = _other_entries(workflow_run.context.get(REVIEWS_KEY, []), inp)
        workflow_run.context = {**workflow_run.context, REVIEWS_KEY: [*earlier, entry]}
        session.commit()


def _other_entries(entries: list[dict[str, Any]], inp: RunChecksInput) -> list[dict[str, Any]]:
    """``entries`` but the one of this attempt, and of this repository when there are several."""
    mine = (inp.attempt, inp.repository)
    return [e for e in entries if (e.get("attempt"), e.get("repository")) != mine]


#: Recorded, failed, when the task's spec cannot be read from the spec engine (#820).
SPEC_CHECK = "spec_readable"

#: The role an agent run records for the task's own repository; none when it is the only one.
_OWN_ROLES = (None, "primary")

#: The checks a model judges; SCF runs every other check it records (#394).
_MODEL_CHECKS = frozenset({INDEPENDENT_REVIEW_CHECK, RED_TEAM_CHECK, CRITERION_AUDIT_CHECK})


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sandbox_facts(
    mirror: Path, policy: Policy, *, run_id: uuid.UUID, workspace_id: uuid.UUID
) -> dict[str, Any]:
    """The sandbox tier the checks ran under and its image digest, if it has one (#394).

    The spec ``run_declared_checks`` resolves: the workspace settings strengthened
    by the policy. A digest is recorded only for a digest-pinned image.
    """
    spec = resolve_sandbox_settings(
        SandboxSettings.from_env(),
        policy.sandbox,
        language=sandbox_toolchain(policy.languages),
        agent_run_id=run_id,
        workspace_id=workspace_id,
        host_worktree_path=str(mirror),
    )
    digest = (spec.image or "").partition("@")[2]
    return {"sandbox_tier": spec.kind.value, "image_digest": digest or None}


def _record_checks(
    factory: sessionmaker[Session],
    inp: RunChecksInput,
    *,
    head: str,
    runs: list[CheckRun],
    held_out: dict[str, Any] | None = None,
    criteria: list[dict[str, Any]] | None = None,
    facts: dict[str, Any] | None = None,
    bound: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Record one check attempt on the workflow run, replacing a retry of the same one.

    Each check keeps its command id, exit status, start time, duration and a redacted
    tail of its output; the attempt keeps the commit it checked and, once the held-out
    scenarios were reached, their counts (#286), and once the criteria were proven,
    each criterion's result (#384). Each check also names its source, ``model`` for a verdict and
    ``gate`` for what SCF ran, with what it is ``bound`` to: the command's sha256, the
    sandbox tier and image digest (#394). ``GET /workflow/runs/{id}`` returns them with
    the run's context. ``facts`` are what the diff gates found beside their checks,
    such as the tests the change weakened or modified (#390), and the version of the
    task's spec the criteria are proven against (#392).
    """
    attempt = {
        **(facts or {}),
        "attempt": inp.attempt,
        **({"repository": inp.repository} if inp.repository else {}),
        "head_commit": head,
        "no_checks_declared": not runs,
        "checks": [
            {
                "id": run.id,
                "exit_code": run.exit_code,
                "timed_out": run.timed_out,
                "passed": run.passed,
                "outcome": run.outcome,
                "started_at": run.started_at.isoformat(),
                "duration_ms": run.duration_ms,
                "output_tail": redact_text(run.output_tail),
                # Every run of the command, first to last, when it was rerun (#402).
                "attempts": [
                    {
                        "exit_code": a.exit_code,
                        "timed_out": a.timed_out,
                        "duration_ms": a.duration_ms,
                    }
                    for a in run.attempts or (run,)
                ],
                "source": "model" if run.id in _MODEL_CHECKS else "gate",
                **(bound or {}).get(run.id, {}),
            }
            for run in runs
        ],
        **({HELD_OUT_KEY: held_out} if held_out is not None else {}),
        **({CRITERIA_KEY: criteria} if criteria is not None else {}),
    }
    with factory() as session:
        workflow_run = _owned_run(session, inp.workflow_run_id, inp.workspace_id)
        earlier = _other_entries(workflow_run.context.get(CHECKS_KEY, []), inp)
        workflow_run.context = {**workflow_run.context, CHECKS_KEY: [*earlier, attempt]}
        session.commit()


def _last_attempts(context: dict[str, Any], before_attempt: int) -> list[dict[str, Any]]:
    """The records of the check attempt just before ``before_attempt``: one per repository."""
    attempts = [a for a in context.get(CHECKS_KEY, []) if a.get("attempt", 0) < before_attempt]
    last = max((a.get("attempt", 0) for a in attempts), default=None)
    return [a for a in attempts if a.get("attempt", 0) == last]


def _continue_attempt(
    objective: AgentObjective, built: AgentRun | None, checked: list[dict[str, Any]]
) -> None:
    """Start ``objective`` on the commits ``built`` left, as a revision does (#1071, #387).

    ``checked`` is what its checks recorded. A repository whose commit is gone from the
    mirror, no longer merges with its base, or failed the secret scan keeps the start it
    had: the base branch, or its pull request within a revision. That scan reads every
    commit, so none on top of a credential could pass it.
    """
    artifacts = ((built.output or {}).get("artifacts") or {}) if built is not None else {}
    if built is None or built.status is not RunStatus.SUCCEEDED:
        return
    several = artifacts.get(REPOSITORIES_KEY)
    credential_in = {
        a.get("repository")
        for a in checked
        for c in a.get("checks", [])
        if c["id"] == SECRET_SCAN_CHECK and not c.get("passed")
    }
    branches = {}
    for target in objective.repo_targets:
        repo = target.repo if several else None
        if repo in credential_in:
            continue
        left = repository_artifacts(artifacts, repo)
        branch, head = left.get("branch"), left.get("head_commit")
        if not (branch and head and left.get("changed", head != left.get("base_commit"))):
            continue
        owner, name = split_repo_name(target.repo)
        mirror = workspace_mirrors(built.workspace_id) / owner / name
        if _merges(mirror, target.base_branch, str(head)):
            branches[target.repo] = {"branch": branch, "head": head}
    if several:
        kept = objective.context.get(REVISION_BRANCHES_KEY) or {}
        if branches:
            objective.context[REVISION_BRANCHES_KEY] = {**kept, **branches}
    elif branches:
        [objective.context[REVISION_BRANCH_KEY]] = branches.values()


def _merges(mirror: Path, base: str, head: str) -> bool:
    """Whether ``head`` is in ``mirror`` and merges with ``base`` without a conflict."""
    merge = subprocess.run(  # nosec B603 B607  # git with an argv list; no shell
        ["git", "-C", str(mirror), "merge-tree", "--write-tree", base, head],
        capture_output=True,
        timeout=60,
    )
    return merge.returncode == 0


def _failing_checks(context: dict[str, Any], before_attempt: int) -> list[dict[str, Any]]:
    """The checks that failed in the attempt just before ``before_attempt`` (#172).

    Never the held-out check: the builder learns only how many scenarios failed (#286).
    A flaky one is marked, so the builder can look for a race it introduced (#402). A
    run over several repositories names each check's own (#381).
    """
    failing: list[dict[str, Any]] = []
    for last in _last_attempts(context, before_attempt):
        where = f"{last['repository']}: " if last.get("repository") else ""
        if last.get("no_checks_declared"):
            failing.append(
                {"id": f"{where}no_checks_declared", "exit_code": None, "output_tail": ""}
            )
            continue
        failing += [
            {
                "id": f"{where}{c['id']}",
                "exit_code": c["exit_code"],
                "output_tail": c["output_tail"],
                **({"flaky": True} if c.get("outcome") == "flaky" else {}),
            }
            for c in last.get("checks", [])
            if not c.get("passed") and c["id"] != HELD_OUT_CHECK
        ]
    return failing


#: What the pull request says about the end-to-end check, by its recorded outcome (#404).
_E2E_SAYS = {
    "ran": f"End-to-end check: `{E2E_CHECK}` ran on this commit and passed.",
    E2E_NOT_REQUIRED: (
        f"End-to-end check: `{E2E_NOT_REQUIRED}`. The change touches no path in "
        "`e2e.paths`, so no journey run verified user-facing behaviour."
    ),
    E2E_NONE_DECLARED: (
        f"End-to-end check: `{E2E_NONE_DECLARED}`. The repository declares no `e2e` "
        "check, so no journey run verified user-facing behaviour."
    ),
}


#: The reviews a revision already replied to on the pull request (#387).
REVIEW_REPLIES_KEY = "review_replies"


def _review_reply(review: dict[str, Any], head: str) -> str:
    """The one reply a revision posts: the comments it addressed and the new head (#387).

    Locations only: the reviewer's text is not echoed back onto the pull request.
    """
    comments = [c for c in review.get("comments") or [] if isinstance(c, dict)]
    addressed = [f"- `{c.get('path')}` line {c.get('line')}" for c in comments] or [
        "- the review's summary"
    ]
    return "\n".join(
        [
            f"Pushed `{head}` to address review {review.get('review_id')}. Addressed:",
            *addressed,
            "",
            "Checks, the independent review and the adversary ran again on this head.",
        ]
    )


def open_pr_service(
    factory: sessionmaker[Session],
    *,
    credentials: Callable[[uuid.UUID, str], GitHubAppCredentials | None] | None = None,
    transport: httpx.BaseTransport | None = None,
    push: Pusher | None = None,
) -> OpenPrFn:
    """Push the run branch and open its pull request, exactly once (#252).

    The branch comes from the workspace's mirror, where the agent committed it. A
    retry finds the pull request the first attempt opened and returns it. The
    repository's code host does the work (#375); without the workspace's credentials
    for it (#186), or with no code host for the connection's provider, the activity
    refuses: nothing can be delivered.

    A target with ``delivery: branch`` opens no pull request (#931): the branch is
    pushed when the workspace has a code host for it and stays in the mirror when it
    has none, and the run records which under ``delivery``, as the direct path does.
    """

    def open_pr(inp: OpenPrInput) -> OpenPrResult:
        with factory() as session:
            workflow_run = _owned_run(session, inp.workflow_run_id, inp.workspace_id)
            task = session.get(Task, workflow_run.task_id)
            targets = list(task.repo_targets or []) if task is not None else []
            agent_run = _attempt_agent_run(
                session, inp.workflow_run_id, inp.workspace_id, inp.attempt
            )
        if len(targets) > 1 and agent_run is not None:
            return open_group(factory, inp, targets, agent_run, open_one)
        return open_one(inp)[0]

    def open_one(inp: OpenPrInput) -> tuple[OpenPrResult, str, CodeHost | None]:
        with factory() as session:
            workflow_run = _owned_run(session, inp.workflow_run_id, inp.workspace_id)
            task = session.get(Task, workflow_run.task_id)
            if task is not None and resolve_task_bases(session, inp.workspace_id, task):
                session.commit()
            changed = changed_since_approval(
                session, workspace_id=inp.workspace_id, spec_id=task.spec_id if task else None
            )
            agent_run = _attempt_agent_run(
                session, inp.workflow_run_id, inp.workspace_id, inp.attempt
            )
            artifacts = ((agent_run.output or {}).get("artifacts") or {}) if agent_run else {}
            artifacts = repository_artifacts(artifacts, inp.repository)
            reviews = [
                r
                for r in workflow_run.context.get(REVIEWS_KEY, [])
                if r.get("verdict") and r.get("repository") == inp.repository
            ]
            checked = next(
                (
                    a
                    for a in _last_attempts(workflow_run.context, sys.maxsize)
                    if a.get("repository") == inp.repository
                ),
                {},
            )
        flaky = [c["id"] for c in checked.get("checks", []) if c.get("outcome") == "flaky"]
        branch = inp.branch_name or artifacts.get("branch")
        head = artifacts.get("head_commit")
        assert task is not None  # workflow_run.task_id is a non-null foreign key
        target = repository_target(task.repo_targets, inp.repository)
        if not branch or not head or target is None:
            raise ApplicationError(
                f"workflow run {inp.workflow_run_id} has no run branch to deliver",
                type="AgentRunNotFound",
                non_retryable=True,
            )
        scope: dict[str, Any] = {
            "workspace_id": inp.workspace_id,
            "run_id": inp.workflow_run_id,
            "session_factory": factory,
            "transport": transport,
        }
        host: CodeHost | None = None
        branch_only = target.delivery == "branch"
        try:
            if credentials is None:
                host = run_code_host(repo=target.repo, **scope)
            else:  # a caller's GitHub App credentials, as tests supply them
                creds = credentials(inp.workspace_id, target.repo)
                host = None if creds is None else github_code_host(creds, **scope)
        except CodeHostUnsupported as exc:
            if not branch_only:
                raise ApplicationError(
                    str(exc), type="CodeHostUnsupported", non_retryable=True
                ) from exc
        if host is None and not branch_only:
            raise ApplicationError(
                "this workspace has no GitHub App credentials or GitLab token for this repository: "
                "the pull request cannot be opened",
                type="GitHubAppNotConfigured",
                non_retryable=True,
            )
        owner, name = split_repo_name(target.repo)
        mirror = workspace_mirrors(inp.workspace_id) / owner / name
        if _commits_ahead(mirror, target.base_branch, str(branch)) == 0:
            # The Celery finalizer's ``no_changes``: hosts refuse an empty pull request.
            raise ApplicationError(
                f"{branch} has no commits ahead of {target.base_branch}: nothing to deliver",
                type="NoChangesToDeliver",
                non_retryable=True,
            )
        if branch_only:
            with factory() as session:  # signed as for a pull request, once per head
                AttestationService(session).attest_pull_request(
                    inp.workflow_run_id, repository=target.repo, head_commit=str(head)
                )
                session.commit()
            if host is not None:
                push_branch(
                    repo_path=mirror,
                    branch=str(branch),
                    repo_full_name=target.repo,
                    workspace_id=inp.workspace_id,
                    host=host,
                    push=push,
                )
            delivery = {
                "mode": "branch",
                "branch": str(branch),
                "commit": str(head),
                "status": "not_configured" if host is None else "pushed",
            }
            _record_on_run(factory, inp.workflow_run_id, inp.workspace_id, {DELIVERY_KEY: delivery})
            return OpenPrResult(delivery="branch"), "", host
        assert host is not None  # refused above
        # A run from a tracker issue leads with the issue's key, so the tracker links it (#379).
        tracker = (workflow_run.context.get("trigger") or {}).get("tracker") or {}
        key = tracker.get("external_key") or task.key
        title = f"{key + ': ' if key else ''}{task.title}"[:120]
        body = (
            f"Opened by SCF workflow run `{inp.workflow_run_id}` for task {task.key or task.id}."
            "\n\nMerging requires human approval through the SCF `pr` gate."
        )
        if repair := proposal_for(workflow_run):
            title = repair.objective
            body = f"{repair.pr_line}\n\n{body}"
        executed_by = artifacts.get("executed_by")
        if executed_by:
            body += (
                f"\n\nAn external runner (`{executed_by}`) made this change. SCF checked it, "
                "but did not see how it was made."
            )
        if reviews:  # the verdict that let the change through (#173)
            review = max(reviews, key=lambda r: r.get("attempt", 0))
            ran = "the runner says it ran on" if executed_by else "the builder ran on"
            body += (
                f"\n\nIndependent review: `{review['verdict']}` by "
                f"`{review.get('reviewer_model')}`; {ran} `{review.get('builder_model')}`."
            )
        if flaky:  # passed only because the policy allows a flaky pass (#402)
            body += (
                "\n\nFlaky checks, failed and then passed on a rerun of the same commit: "
                + ", ".join(f"`{name}`" for name in flaky)
                + "."
            )
        if e2e := checked.get(E2E_CHECK):  # what proved user-facing behaviour (#404)
            body += "\n\n" + _E2E_SAYS.get(e2e, f"End-to-end check `{E2E_CHECK}`: `{e2e}`.")
        if changed is not None:  # the run went on; whoever merges must know (#775)
            body += f"\n\n{changed[0]}"
        with factory() as session:
            # Signed before a person sees the pull request, once per head commit (#175).
            attestation = AttestationService(session).attest_pull_request(
                inp.workflow_run_id, repository=target.repo, head_commit=str(head)
            )
            session.commit()
            body += (
                f"\n\nAttestation `{attestation.id}`: payload sha256 "
                f"`{attestation.payload_hash}`, key `{attestation.keyid}`. Verify it with "
                f"`scf-verify --run {inp.workflow_run_id} --attestation-id {attestation.id}`."
            )
        replied = inp.review is not None and inp.review.get("review_id") in (
            workflow_run.context.get(REVIEW_REPLIES_KEY) or []
        )
        pr = push_and_open_pr(
            repo_path=mirror,
            branch=str(branch),
            repo_full_name=target.repo,
            base_branch=target.base_branch,
            title=title,
            body=body,
            host=host,
            workspace_id=inp.workspace_id,
            push=push,
            reuse_existing=True,
            reply=None if inp.review is None or replied else _review_reply(inp.review, str(head)),
        )
        with factory() as session:
            workflow_run = _owned_run(session, inp.workflow_run_id, inp.workspace_id)
            # The branch and head a revision continues from (#387).
            opened = {"number": pr.number, "url": pr.url, "branch": str(branch), "head": str(head)}
            update: dict[str, Any] = {PULL_REQUEST_KEY: opened}
            if inp.repository is not None:
                primary = target.role == "primary"
                update = pull_request_records(
                    workflow_run.context, target.repo, opened, primary=primary
                )
            if changed is not None and not workflow_run.context.get(PULL_REQUEST_KEY):
                update[SPEC_FACTS_TOLD_KEY] = {"digest": changed[1], "tries": 0, "told": True}
            if inp.review is not None and not replied:
                done = workflow_run.context.get(REVIEW_REPLIES_KEY) or []
                update[REVIEW_REPLIES_KEY] = [*done, inp.review.get("review_id")]
            workflow_run.context = {**workflow_run.context, **update}
            session.commit()
        return OpenPrResult(pr_number=pr.number, pr_url=pr.url), body, host

    return open_pr
