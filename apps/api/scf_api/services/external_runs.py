"""Runs an external runner executes (#208, spec L seam 5): lease, report, end.

A runner is outside SCF: nothing it sends is trusted, and what it reports is stored as its
report (ADR-0022). Each transition is one conditional update of the run's ``external_run``
row, so two runners cannot both lease a run and a run ends once. The lease token is
returned once and only its SHA-256 is kept.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, Select, and_, false, or_, select, update
from sqlalchemy.orm import Session

from scf_api.auth.rbac import Permission, permissions_for
from scf_api.observability.redaction import redact_text
from scf_api.services.run_record import RunEventSink
from scf_contracts import AgentRunResult, RunEventDraft, RunEventType, RunStatus
from scf_contracts.audit import AuditEvent
from scf_contracts.enums import RunStopReason, UserRole
from scf_contracts.run_events import OBSERVED_BY_SCF
from scf_db.audit.writer import SqlAuditWriter
from scf_db.factory_pause import pauses_in_force
from scf_db.models import (
    AgentRun,
    ExternalRun,
    ExternalRunner,
    ExternalRunnerOptIn,
    User,
    WorkflowRun,
)
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_db.task_board import agent_run_ended, agent_run_started

__all__ = [
    "GOVERNED_WAIT",
    "LEASE_EXPIRED",
    "OPT_IN_REVOKED",
    "RUNNER_REPORT_KEY",
    "RUNNER_RESULT_PATH",
    "RUNNER_TOKEN_PREFIX",
    "WAITED_TOO_LONG",
    "WORKFLOW_LEFT",
    "Lease",
    "RunnerCaller",
    "claim_end",
    "end_external_run",
    "end_revoked_runs",
    "end_unawaited_runs",
    "ended_by",
    "expire_leases",
    "lease_run",
    "may_run",
    "observer_of",
    "renew_lease",
    "runner_owners",
    "runner_sink",
    "runners_allowed",
    "verify_runner_token",
]

#: Every lease token starts with this; no API key, session, personal or run token does.
RUNNER_TOKEN_PREFIX = "scf_runner_"
#: The result route's path, for its own body bound: the bundle comes with the result.
RUNNER_RESULT_PATH = r"/runner/runs/[^/]+/result"
LEASE_EXPIRED = "runner lease expired"
OPT_IN_REVOKED = "runner opt-in revoked"
WORKFLOW_LEFT = "the workflow no longer waits for this run"
WAITED_TOO_LONG = "no external runner finished the run in time"
#: How long a workflow's agent step waits for a runner: under the two hours the workflow
#: allows the step, so the step ends with a reason and not with a timeout (#264).
GOVERNED_WAIT = timedelta(minutes=110)
#: The artifact that holds what the runner said about its own run (#262).
RUNNER_REPORT_KEY = "runner_reported"

SessionFactory = Callable[[], Session]


@dataclass(frozen=True)
class Lease:
    """A leased run; ``token`` is the plaintext, returned once and never stored."""

    run: AgentRun
    row: ExternalRun
    expires_at: datetime
    token: str = field(repr=False)


@dataclass(frozen=True)
class RunnerCaller:
    """The lease a verified token belongs to; every id comes from the lease's own row."""

    lease_id: uuid.UUID
    run_id: uuid.UUID
    workspace_id: uuid.UUID
    runner_id: uuid.UUID
    #: The run's repository target, if it has one.
    repo: str | None = None


def observer_of(runner_id: uuid.UUID) -> str:
    """How a run's events name the runner (ADR-0022)."""
    return f"runner:{runner_id}"


def _digest(token: str) -> str:
    # The token carries 256 random bits, so an unkeyed hash cannot be reversed.
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _changed(session: Session, statement: Any) -> bool:
    return bool(cast("CursorResult[Any]", session.execute(statement)).rowcount)


def may_run(user: User | None, workspace_id: uuid.UUID) -> bool:
    """Whether ``user`` is an active person of the workspace whose role may run agents."""
    return (
        user is not None
        and user.workspace_id == workspace_id
        and user.is_active
        and Permission.RUN_AGENT in permissions_for(UserRole(user.role.value))
    )


def _opt_in(session: Session, workspace_id: uuid.UUID) -> ExternalRunnerOptIn | None:
    return session.scalar(
        select(ExternalRunnerOptIn).where(ExternalRunnerOptIn.workspace_id == workspace_id)
    )


def runner_owners(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    agent_run_id: uuid.UUID | None,
    workflow_run_id: uuid.UUID | None,
) -> set[uuid.UUID]:
    """The people whose runners made commits in a change: its agent run's, and those of every
    attempt and revision of its workflow run. Read off SCF's own lease rows and import."""
    if agent_run_id is None and workflow_run_id is None:
        return set()
    workflow = select(AgentRun.workflow_run_id).where(
        AgentRun.id == agent_run_id, AgentRun.workflow_run_id.is_not(None)
    )
    change = [AgentRun.id == agent_run_id, AgentRun.workflow_run_id.in_(workflow)]
    if workflow_run_id is not None:  # compared with None it would match every ungoverned run
        change.append(AgentRun.workflow_run_id == workflow_run_id)
    rows = session.execute(
        select(ExternalRunner.owner_user_id, ExternalRun.base_commit, AgentRun.output)
        .join(ExternalRun, ExternalRun.runner_id == ExternalRunner.id)
        .join(AgentRun, AgentRun.id == ExternalRun.agent_run_id)
        .where(ExternalRun.workspace_id == workspace_id, or_(*change))
    )
    owners = set()
    for owner, leased_at, output in rows:
        # Not the artifacts' base: that is where the whole change starts, which for a
        # revision is before the commit it was leased at (#1071).
        head = ((output or {}).get("artifacts") or {}).get("head_commit")
        if head not in (None, leased_at):
            owners.add(owner)
    return owners


def runners_allowed(session: Session, workspace_id: uuid.UUID, environment: str) -> bool:
    """Whether the workspace allows external runners (#263): what its administrator set.

    Where nobody set anything only development allows them, whose switch is enough (#208).
    """
    row = _opt_in(session, workspace_id)
    return row.enabled if row is not None else environment == "development"


def _factory(session: Session) -> SessionFactory:
    bind = session.get_bind()
    return lambda: Session(bind)


def runner_sink(session: Session, caller: RunnerCaller) -> RunEventSink:
    """Stores what the runner reports, as the runner's report."""
    return RunEventSink(
        caller.run_id,
        caller.workspace_id,
        session_factory=_factory(session),
        redact=redact_text,
        observed_by=observer_of(caller.runner_id),
    )


def lease_run(
    session: Session, runner: ExternalRunner, *, run_id: uuid.UUID | None, seconds: int
) -> Lease | None:
    """Lease the parked run ``run_id``, or the longest parked one; ``None`` if there is none.

    Only the runs the runner's owner started, unless the workspace's opt-in lets any runner
    take them (#263). A run the factory is paused for stays parked (#610).
    """
    opt_in = _opt_in(session, runner.workspace_id)
    parked = (
        select(ExternalRun.id, ExternalRun.agent_run_id)
        .where(
            ExternalRun.workspace_id == runner.workspace_id,
            ExternalRun.runner_id.is_(None),
            ExternalRun.ended_at.is_(None),
            # Not before the worker resolved what a repository run starts from.
            ExternalRun.repo.is_(None) | ExternalRun.base_commit.is_not(None),
        )
        .order_by(ExternalRun.created_at, ExternalRun.id)
        .limit(10)
    )
    if opt_in is None or not opt_in.any_runner:
        parked = parked.where(ExternalRun.started_by == runner.owner_user_id)
    if run_id is not None:
        parked = parked.where(ExternalRun.agent_run_id == run_id)
    for lease_id, agent_run_id in session.execute(parked).all():
        run = session.get(AgentRun, agent_run_id)
        assert run is not None  # the lease row cascades with its run
        repos = [t["repo"] for t in (run.inputs or {}).get("repo_targets") or []]
        if pauses_in_force(session, runner.workspace_id, repos):
            continue
        token = f"{RUNNER_TOKEN_PREFIX}{lease_id.hex}_{secrets.token_urlsafe(32)}"
        now = datetime.now(UTC)
        expires_at = now + timedelta(seconds=seconds)
        won = _changed(
            session,
            update(ExternalRun)
            .where(
                ExternalRun.id == lease_id,
                ExternalRun.runner_id.is_(None),
                ExternalRun.ended_at.is_(None),
            )
            .values(runner_id=runner.id, token_sha256=_digest(token), expires_at=expires_at)
            .execution_options(synchronize_session=False),
        )
        if not won:  # another runner took it meanwhile
            session.rollback()
            continue
        run.status = DbRunStatus.RUNNING
        run.started_at = now
        agent_run_started(session, run)
        SqlAuditWriter(session).emit(
            AuditEvent(
                workspace_id=run.workspace_id,
                action="external_runner.leased",
                actor_id=runner.owner_user_id,
                target_type="agent_run",
                target_id=run.id,
                details={"runner_id": str(runner.id)},
            )
        )
        session.commit()
        observer = observer_of(runner.id)
        RunEventSink(
            run.id, run.workspace_id, session_factory=_factory(session), redact=redact_text
        ).emit(
            RunEventDraft(
                type=RunEventType.THREAD_STARTED,
                summary="Leased to an external runner",
                payload={"executed_by": observer},
            )
        )
        row = session.get(ExternalRun, lease_id)
        assert row is not None
        return Lease(run, row, expires_at, token)
    return None


def verify_runner_token(
    session: Session, token: str, run_id: uuid.UUID, *, ended: bool = False
) -> RunnerCaller | None:
    """The live lease ``token`` holds on ``run_id``; ``None`` for anything else.

    With ``ended``, a lease that its own result ended counts too, for a repeat of it.
    The runner's owner must still be allowed to run agents: a lease ends with the
    person's access, not only with its expiry.
    """
    if not token.startswith(RUNNER_TOKEN_PREFIX):
        return None
    lease_hex, _, secret = token.removeprefix(RUNNER_TOKEN_PREFIX).partition("_")
    try:
        lease_id = uuid.UUID(hex=lease_hex)
    except ValueError:
        return None
    live = and_(ExternalRun.ended_at.is_(None), ExternalRun.expires_at > datetime.now(UTC))
    lease = session.scalar(
        select(ExternalRun).where(
            ExternalRun.id == lease_id,
            ExternalRun.agent_run_id == run_id,
            or_(live, ExternalRun.result_sha256.is_not(None)) if ended else live,
        )
    )
    if lease is None or lease.runner_id is None or not secret:
        return None
    if not hmac.compare_digest(lease.token_sha256 or "", _digest(token)):
        return None
    runner = session.get(ExternalRunner, lease.runner_id)
    if runner is None or runner.removed_at is not None:
        return None
    if not may_run(session.get(User, runner.owner_user_id), lease.workspace_id):
        return None
    return RunnerCaller(lease.id, run_id, lease.workspace_id, runner.id, lease.repo)


def renew_lease(session: Session, caller: RunnerCaller, seconds: int) -> datetime | None:
    """Move the lease's expiry forward; ``None`` when the lease is over."""
    now = datetime.now(UTC)
    expires_at = now + timedelta(seconds=seconds)
    renewed = _changed(
        session,
        update(ExternalRun)
        .where(
            ExternalRun.id == caller.lease_id,
            ExternalRun.ended_at.is_(None),
            ExternalRun.expires_at > now,
        )
        .values(expires_at=expires_at)
        .execution_options(synchronize_session=False),
    )
    session.commit()
    return expires_at if renewed else None


def claim_end(
    session: Session,
    caller: RunnerCaller,
    result: AgentRunResult | None = None,
    bundle: bytes | None = None,
    *,
    digest: str | None = None,
) -> bool:
    """End the live lease for its result; ``False`` when it is already over.

    ``digest`` names the request, for :func:`ended_by`.

    With a ``bundle`` both are stored for the worker, whose close-out ends the run (#261).
    """
    now = datetime.now(UTC)
    claimed = _changed(
        session,
        update(ExternalRun)
        .where(
            ExternalRun.id == caller.lease_id,
            ExternalRun.ended_at.is_(None),
            ExternalRun.expires_at > now,
        )
        .values(
            ended_at=now,
            result=result.model_dump(mode="json") if result is not None else None,
            bundle=bundle,
            result_sha256=digest,
        )
        .execution_options(synchronize_session=False),
    )
    session.commit()
    return claimed


def ended_by(session: Session, caller: RunnerCaller, digest: str) -> bool:
    """Whether the request ``digest`` names is the one that ended the lease."""
    return digest == session.scalar(
        select(ExternalRun.result_sha256).where(ExternalRun.id == caller.lease_id)
    )


def end_external_run(
    session: Session, run_id: uuid.UUID, result: AgentRunResult, *, observed_by: str
) -> bool:
    """Store the terminal event, then the outcome, once; ``False`` when the run had ended.

    The event goes first: a stream that sees the final status may stop. A repeat after a
    crash between the two stores neither twice.
    """
    run = session.get(AgentRun, run_id)
    if run is None or run.completed_at is not None:
        return False
    if run.workflow_run_id is None:  # it passed no gate, and its record says so (#277)
        result.artifacts |= {"governance": "none"}
    done = result.status is RunStatus.SUCCEEDED
    draft = RunEventDraft(
        type=RunEventType.THREAD_COMPLETED if done else RunEventType.THREAD_FAILED,
        summary=result.summary or result.error or f"Run {result.status.value}",
        payload={"status": result.status.value, "error": result.error},
    )
    workspace_id = run.workspace_id
    session.commit()  # the sink writes through its own session
    RunEventSink(
        run_id,
        workspace_id,
        session_factory=_factory(session),
        redact=redact_text,
        observed_by=observed_by,
    ).emit(draft, idempotency_key="external-run-ended")
    run = session.get(AgentRun, run_id, with_for_update=True, populate_existing=True)
    if run is None or run.completed_at is not None:
        session.rollback()
        return False
    run.status = DbRunStatus(result.status.value)
    run.output = result.model_dump(mode="json")
    agent_run_ended(session, run)
    run.completed_at = datetime.now(UTC)
    session.commit()
    return True


def end_revoked_runs(session: Session, workspace_id: uuid.UUID | None = None) -> int:
    """End each parked or leased run of a workspace that turned runners off; how many (#263).

    A run whose bundle was already accepted is closed out. The sweep repeats this for all
    workspaces, for a lease or a run that came in as the opt-in was turned off.
    """
    revoked = (
        select(ExternalRun.agent_run_id, ExternalRun.runner_id)
        .join(AgentRun, AgentRun.id == ExternalRun.agent_run_id)
        .join(ExternalRunnerOptIn, ExternalRunnerOptIn.workspace_id == ExternalRun.workspace_id)
        .where(
            ExternalRunnerOptIn.enabled == false(),
            ExternalRun.bundle.is_(None),
            AgentRun.completed_at.is_(None),
        )
    )
    if workspace_id is not None:
        revoked = revoked.where(ExternalRun.workspace_id == workspace_id)
    return _end_unbundled(session, revoked, OPT_IN_REVOKED)


def end_unawaited_runs(session: Session, *, now: datetime | None = None) -> int:
    """End each run whose workflow no longer waits for it, or has waited long enough; how many.

    The workflow left its agent step (a person cancelled it, or its worker died), or no
    runner finished the run in :data:`GOVERNED_WAIT` (#264).
    """
    governed = (
        select(ExternalRun.agent_run_id, ExternalRun.runner_id)
        .join(AgentRun, AgentRun.id == ExternalRun.agent_run_id)
        .join(WorkflowRun, WorkflowRun.id == AgentRun.workflow_run_id)
        .where(ExternalRun.bundle.is_(None), AgentRun.completed_at.is_(None))
    )
    left = governed.where(WorkflowRun.current_state != "executing")
    late = governed.where(ExternalRun.created_at < (now or datetime.now(UTC)) - GOVERNED_WAIT)
    return _end_unbundled(session, left, WORKFLOW_LEFT) + _end_unbundled(
        session, late, WAITED_TOO_LONG
    )


def _end_unbundled(session: Session, runs: Select[uuid.UUID, uuid.UUID | None], reason: str) -> int:
    """End each of ``runs`` (its id and its runner's) as failed, unless a bundle came in."""
    ended = 0
    for run_id, runner_id in session.execute(runs).all():
        still = _changed(
            session,
            update(ExternalRun)
            .where(ExternalRun.agent_run_id == run_id, ExternalRun.bundle.is_(None))
            .values(ended_at=datetime.now(UTC))
            .execution_options(synchronize_session=False),
        )
        session.commit()
        if not still:  # its bundle came in meanwhile
            continue
        failed = AgentRunResult(
            run_id=run_id,
            status=RunStatus.FAILED,
            error=reason,
            stop_reason=RunStopReason.ERROR,
            stop_detail=reason,
            artifacts={"executed_by": observer_of(runner_id)} if runner_id else {},
        )
        ended += end_external_run(session, run_id, failed, observed_by=OBSERVED_BY_SCF)
    return ended


def expire_leases(session: Session, *, now: datetime | None = None) -> int:
    """End every run whose lease ran out without a result, as failed; how many.

    Nothing leases such a run again. A run whose result was claimed but never recorded,
    because the API stopped in between, ends the same way.
    """
    now = now or datetime.now(UTC)
    overdue = session.execute(
        select(ExternalRun.id, ExternalRun.agent_run_id, ExternalRun.runner_id)
        .join(AgentRun, AgentRun.id == ExternalRun.agent_run_id)
        .where(
            ExternalRun.runner_id.is_not(None),
            ExternalRun.expires_at <= now,
            ExternalRun.bundle.is_(None),  # else its close-out ends the run
            AgentRun.completed_at.is_(None),
        )
    ).all()
    ended = 0
    for lease_id, run_id, runner_id in overdue:
        assert runner_id is not None  # the query asks for it
        # Conditional: a renewal that came in after the read keeps its lease.
        over = _changed(
            session,
            update(ExternalRun)
            .where(ExternalRun.id == lease_id, ExternalRun.expires_at <= now)
            .values(ended_at=now)
            .execution_options(synchronize_session=False),
        )
        session.commit()
        if not over:
            continue
        failed = AgentRunResult(
            run_id=run_id,
            status=RunStatus.FAILED,
            error=LEASE_EXPIRED,
            stop_reason=RunStopReason.ERROR,
            stop_detail=LEASE_EXPIRED,
            artifacts={"executed_by": observer_of(runner_id)},
        )
        ended += end_external_run(session, run_id, failed, observed_by=OBSERVED_BY_SCF)
    return ended
