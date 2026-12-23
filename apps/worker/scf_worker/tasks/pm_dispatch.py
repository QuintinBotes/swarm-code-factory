"""Issue-driven dispatch + run write-back (spec M M3/M2).

Three entry points use data SCF already persists:

* :func:`dispatch_run` — resolve a configured intake source from a linked
  board task. Recheck its evidence and repository policy under the dispatch
  locks, including on every queue pickup (#628).

* :func:`maybe_dispatch` — given one verified, deduped tracker webhook
  delivery plus the adapter's parsed hint subset (labels added / sender),
  decide *fail-closed* (ADR-0007) whether a label event may start an agent
  run, and if so create + enqueue it through the same code path as
  ``POST /agent/runs`` (:func:`scf_api.services.agent_dispatch.create_and_enqueue_run`).
  The objective is built from the issue *re-fetched through the adapter*,
  never from the webhook payload (ADR-0014). With the Temporal backend
  selected the label starts a governed workflow run for the issue's board task
  instead, which walks every gate, the spec gate first (#171). Every refusal is returned as a
  reason for the caller to record on the delivery — never an error to GitHub.
  ``scf.pm.process_webhook`` calls this inline (single owner of the delivery
  row); the ``scf.pm.dispatch_issue`` task below is the standalone re-drive
  seam for the same logic. An issue that finds its connection at
  ``max_active_runs`` is queued instead (#386); :func:`start_next_queued` starts
  the next one, by priority then age and only once its dependencies are closed,
  when a dispatched run ends. While dispatch is paused for the workspace (a run
  found the model provider out of credit, #393), or the factory is paused (#610),
  every allowed issue is queued;
  :func:`resume_dispatch_queue` starts them once a person resumes.

* :func:`post_run_writeback` — when a run that carries a tracker ref reaches a
  terminal state, post exactly one run-state comment (state, PR link if any,
  whether the change has a verified attestation, hidden
  ``<!-- scf:run:<run_id> -->`` marker) to the originating issue and, only when a
  PR was opened, apply the connection's mapped
  ``status_on_pr_opened`` transition. Best-effort: failures are logged and
  recorded on the run row, never raised into the run's outcome. A governed run
  writes back from its workflow states instead (:func:`post_workflow_writeback`).

A label added on a Jira, Linear or GitLab issue triggers the same way (#378):
each parser hands over a typed :class:`~scf_contracts.pm.TriggerHint`. Status
transition, assignment and mention triggers are out of scope.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from scf_agent.providers.base import ModelCreditExhausted
from scf_api.cli_verify import resolve_verification_key, verify_stored_attestation
from scf_api.observability.audit import AuditCategory, AuditEntry, AuditLog
from scf_api.schemas.pm import LABEL_TRIGGER_PROVIDERS, PMDispatchConfig
from scf_api.services.agent_dispatch import (
    AgentEnqueueFailed,
    FactoryPaused,
    RepoNotConnected,
    SpendCapRefused,
    TaskBlocked,
    TaskNotFound,
    UngovernedRunRefused,
    build_tracker_objective,
    claim_task_repository,
    create_and_enqueue_run,
    refuse_other_github_server,
    refuse_spent_caps,
    repo_connected,
    session_analytics,
    with_default_branches,
)
from scf_api.services.board_routes import MULTI_REPOSITORY_ROUTE, NotRouted, routed_targets
from scf_api.services.factory_pause import FACTORY_PAUSED
from scf_api.services.observability_analytics_service import build_analytics_service
from scf_api.services.pm_service import PMConnectionService
from scf_contracts import AgentObjective, AgentRunResult, RunStatus, WorkflowRun
from scf_contracts.attestation import (
    CHANGE_PROVENANCE_PREDICATE_TYPE,
    DsseEnvelope,
    decode_statement,
)
from scf_contracts.automation import IntakeSource
from scf_contracts.pm import ExternalTask, StatusCategory, TriggerHint
from scf_contracts.run_context import DELIVERY_KEY, PULL_REQUEST_KEY, PULL_REQUESTS_KEY
from scf_db.attest.repository import AttestationRepository
from scf_db.factory_pause import pauses_in_force
from scf_db.models import AgentRun, Task
from scf_db.models.enums import PMConnectionStatus, PMProvider, PMSyncDirection
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_db.models.pm import (
    QUEUE_PICK_ORDER,
    PMConnection,
    PMDispatchPause,
    PMDispatchQueueEntry,
    PMTaskLink,
    PMWebhookDelivery,
)
from scf_db.models.runs import WorkflowRun as DbWorkflowRun
from scf_integrations.code_hosts import RepositoryOnOtherServer
from scf_integrations.errors import GitHubError
from scf_integrations.github import REPOSITORY_PERMISSIONS, GitHubClient
from scf_integrations.pm import PMError
from scf_integrations.pm.errors import NoTransition
from scf_integrations.pm.sync_engine import render_run_comment
from scf_worker.celery_app import RELIABILITY, celery_app
from scf_worker.reliability import ScfTask as ScfReliableTask
from scf_worker.reliability import TransientError
from scf_worker.run_record import EXECUTOR_KEY
from scf_worker.tasks import intake

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

logger = logging.getLogger(__name__)

#: Standalone re-drive task for one delivery's dispatch decision. Registered
#: when this module is imported — which ``scf_worker.tasks.pm_sync`` (in the
#: Celery ``include`` list) does — mirroring ``register_pm_sync_tasks``.
PM_DISPATCH_TASK = "scf.pm.dispatch_issue"
#: Duplicate and already-fixed checks on a newly opened issue (#398, ``tasks.triage``).
TRIAGE_TASK = "scf.pm.triage_issue"
#: Starts a workspace's queued issues once a person resumes dispatch (#393).
PM_RESUME_DISPATCH_TASK = "scf.pm.resume_dispatch"

_ACTIVE_RUN_STATUSES = (DbRunStatus.PENDING, DbRunStatus.RUNNING)
#: A workflow run waiting at a gate is still active (it holds its issue's slot).
_ACTIVE_WORKFLOW_STATUSES = (*_ACTIVE_RUN_STATUSES, DbRunStatus.ESCALATED)

#: How long GitHub's answer about one sender on one repository is reused (#391).
SENDER_PERMISSION_TTL_S = 300.0
_permission_cache: dict[tuple[uuid.UUID, str, str], tuple[str, float]] = {}
_monotonic = time.monotonic


class SenderPermissionUnknown(TransientError):
    """GitHub could not say what the label's sender may do: never dispatch, retry (#391)."""


class _SenderAudit(AuditLog):
    """``audit`` with the sender's resolved repository permission on every row (#391)."""

    def __init__(self, inner: AuditLog, permission: str) -> None:
        super().__init__(inner.store)
        self._inner = inner
        self._permission = permission

    def record(self, **kwargs: Any) -> AuditEntry:
        metadata = {**(kwargs.pop("metadata", None) or {}), "sender_permission": self._permission}
        return self._inner.record(**kwargs, metadata=metadata)


def _github_client_for(
    session: Session, workspace_id: uuid.UUID, repo: str
) -> GitHubClient | None:  # pragma: no cover - prod seam
    from scf_api.services.pull_request_status import workspace_github_client

    return workspace_github_client(session, workspace_id, repo)


def _sender_permission(
    session_factory: sessionmaker[Session], workspace_id: uuid.UUID, repo: str, login: str
) -> str | None:
    """``login``'s role on ``repo`` from GitHub, reused for five minutes; ``None`` when
    GitHub cannot answer. The client carries an installation token for ``repo`` only."""
    key = (workspace_id, repo.lower(), login.lower())
    cached = _permission_cache.get(key)
    if cached is not None and cached[1] > _monotonic():
        return cached[0]
    try:
        with session_factory() as session:
            client = _github_client_for(session, workspace_id, repo)
        if client is None:
            return None
        try:
            permission = client.collaborator_permission(repo, login)
        finally:
            client.close()
    except (GitHubError, httpx.HTTPError):
        logger.warning("GitHub did not say what %s may do on %s", login, repo, exc_info=True)
        return None
    _permission_cache[key] = (permission, _monotonic() + SENDER_PERMISSION_TTL_S)
    return permission


@dataclass(frozen=True)
class DispatchOutcome:
    """One dispatch evaluation: ``not_applicable`` | ``skipped`` | ``queued`` | ``dispatched``."""

    action: str
    reason: str | None = None
    run_id: str | None = None


def _default_run_enqueue(objective: AgentObjective) -> None:  # pragma: no cover - prod seam
    from scf_api.routers.agent import enqueue_agent_run

    enqueue_agent_run(objective)


def _trigger_hint(provider: PMProvider, payload: dict | None) -> TriggerHint | None:
    """The parser's typed label-added hint, else ``None``.

    A GitHub Issues delivery queued before the hint existed carries only the
    older ``label`` / ``sender_login`` keys; it is read from those.
    """
    if not payload:
        return None
    raw = payload.get("trigger")
    if (
        raw is None
        and provider == PMProvider.GITHUB_ISSUES
        and payload.get("event") == "issues"
        and payload.get("action") == "labeled"
    ):
        raw = {"labels_added": [payload.get("label")], "sender_id": payload.get("sender_login")}
    try:
        return TriggerHint.model_validate(raw) if raw is not None else None
    except ValidationError:
        return None


def _parse_dispatch_config(connection: PMConnection) -> PMDispatchConfig | None:
    try:
        return PMDispatchConfig.model_validate((connection.config or {}).get("dispatch") or {})
    except ValidationError:
        return None


def _aware(value: datetime | None) -> datetime:
    """Normalise a (possibly naive, e.g. SQLite-read) timestamp to aware UTC."""
    if value is None:
        return datetime.now(UTC)
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _hard_time_limit_s() -> int:
    """The worker's hard task time limit (Celery config), with a safe fallback."""
    try:
        return int(celery_app.conf.task_time_limit or 360)
    except (TypeError, ValueError):  # pragma: no cover - misconfigured conf
        return 360


def _dispatch_guard(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    connection_id: uuid.UUID,
    external_id: str,
    delivery_id: str,
    payload_hash: str | None = None,
    max_active_runs: int,
    now: datetime | None = None,
) -> str | None:
    """A skip reason when an idempotency / concurrency guard trips, else None.

    Guards, in order: this very delivery — or another delivery with the same
    signed body (``payload_hash``) — already produced a run (a re-queued or
    replayed task can never enqueue twice); another run for the same issue is
    still queued/running; the connection is at its ``max_active_runs`` cap.

    Only the scalars the guard needs are selected (status plus the tracker
    ``connection_id`` / ``external_id`` / ``delivery_id`` / ``payload_hash``
    read through JSON paths), restricted to rows that are active or created
    in the last 7 days — ``steps``/``output`` are never loaded.

    A PENDING/RUNNING row counts as active while it is queued (no
    ``started_at``, created within the last day) or within the agent run's hard
    time limit (#635) plus 10 minutes of the worker starting it, so a run whose worker
    died without recording an outcome cannot block its issue and cap slot
    forever, and a run still waiting in the broker keeps counting. A run launched
    to an executor (#239) counts until it is closed out: its unit may run for the
    wall-clock limit, and the launched-run reconciler always closes it out.
    """
    now = _aware(now) if now is not None else datetime.now(UTC)
    recent_cutoff = now - timedelta(days=7)
    # shortcut: this age bound stands in for a stale-run reaper that should
    # terminally close dead PENDING/RUNNING runs; replace the bound with it.
    started_cutoff = now - timedelta(seconds=RELIABILITY.agent_run_time_limit + 600)
    queued_cutoff = now - timedelta(days=1)
    tracker_connection = AgentRun.inputs[("context", "tracker", "connection_id")].as_string()
    tracker_external = AgentRun.inputs[("context", "tracker", "external_id")].as_string()
    tracker_delivery = AgentRun.inputs[("context", "tracker", "delivery_id")].as_string()
    tracker_hash = AgentRun.inputs[("context", "tracker", "payload_hash")].as_string()
    executor = AgentRun.output[(EXECUTOR_KEY, "name")].as_string()
    rows = session.execute(
        select(
            AgentRun.status,
            AgentRun.created_at,
            AgentRun.started_at,
            tracker_external,
            tracker_delivery,
            tracker_hash,
            executor,
        ).where(
            AgentRun.workspace_id == workspace_id,
            tracker_connection == str(connection_id),
            or_(
                AgentRun.status.in_(_ACTIVE_RUN_STATUSES),
                AgentRun.created_at >= recent_cutoff,
            ),
        )
    ).all()
    active_for_connection = 0
    for status, created_at, started_at, run_external, run_delivery, run_hash, launched in rows:
        if run_delivery == delivery_id or (payload_hash and run_hash == payload_hash):
            return "already_dispatched"
        alive = (
            launched is not None
            or (started_at is not None and _aware(started_at) > started_cutoff)
            or (started_at is None and _aware(created_at) > queued_cutoff)
        )
        if status in _ACTIVE_RUN_STATUSES and alive:
            if run_external == external_id:
                return "issue_run_active"
            active_for_connection += 1
    if active_for_connection >= max_active_runs:
        return "max_active_runs_reached"
    return None


def _lock_dispatch(
    session: Session,
    connection: PMConnection,
    delivery: PMWebhookDelivery,
    repo: str | None,
    item: intake.IntakeItem | None,
) -> str | None:
    """Hold the board lock through queueing or run creation, then check intake under it."""
    if item is None:
        session.execute(
            select(PMConnection.id).where(PMConnection.id == connection.id).with_for_update()
        )
        return None
    current = session.get(PMConnection, connection.id, with_for_update=True)
    if (
        current is None
        or current.workspace_id != connection.workspace_id
        or current.status != PMConnectionStatus.CONNECTED
        or current.sync_direction == PMSyncDirection.OUTBOUND_ONLY
        or current.config != connection.config
        or current.external_project_key != connection.external_project_key
    ):
        return "connection_changed"
    assert repo is not None and delivery.external_id is not None
    return intake.refusal(session, current, repo, item, delivery.external_id)


def dispatch_run(
    session_factory: sessionmaker[Session],
    workspace_id: uuid.UUID,
    task_id: uuid.UUID,
    source: IntakeSource,
    *,
    connections: PMConnectionService,
    queued: PMDispatchQueueEntry | None = None,
    stage: bool = False,
    enqueue_run: Callable[[AgentObjective], None] | None = None,
) -> DispatchOutcome:
    """Resolve the action from a linked task. No caller supplies a repo or objective."""
    with session_factory() as session:
        task = session.get(Task, task_id)
        if task is None or task.workspace_id != workspace_id:
            return DispatchOutcome("skipped", "no_board_task")
        if source not in intake.settings(session, workspace_id).sources:
            if source == IntakeSource.REPAIR:
                return DispatchOutcome("skipped", "repair_source_unavailable")
            return DispatchOutcome("skipped", "intake_source_disabled")
        item = intake.evidence(session, task, source)
        if item is None:
            return DispatchOutcome("skipped", "missing_intake_evidence")
        links = session.scalars(
            select(PMTaskLink).where(
                PMTaskLink.workspace_id == workspace_id, PMTaskLink.scf_task_id == task_id
            )
        ).all()
        if len(links) != 1:
            return DispatchOutcome("skipped", "expected_one_tracker_link")
        link = links[0]
        if queued is not None and (
            queued.delivery_id != item.delivery_id
            or queued.connection_id != link.connection_id
            or queued.external_id != link.external_id
        ):
            return DispatchOutcome("skipped", "intake_evidence_changed")
        connection = connections.get_connection_any_workspace(link.connection_id)
        if (
            connection is None
            or connection.workspace_id != workspace_id
            or connection.project_id != task.project_id
            or connection.status != PMConnectionStatus.CONNECTED
            or connection.sync_direction == PMSyncDirection.OUTBOUND_ONLY
        ):
            return DispatchOutcome("skipped", "connection_unavailable")
        # A transient reference for the shared guards and queue, never persisted
        # as a received or signed webhook.
        delivery = PMWebhookDelivery(
            connection_id=connection.id,
            provider=connection.provider,
            delivery_id=item.delivery_id,
            external_id=link.external_id,
            payload_hash=item.delivery_id,
            received_at=task.updated_at,
        )
    outcome = maybe_dispatch(
        session_factory,
        connection=connection,
        delivery=delivery,
        payload={"intake": item.model_dump(mode="json")},
        connections=connections,
        enqueue_run=enqueue_run,
        item=item,
        stage=stage,
    )
    if outcome.action == "skipped" and outcome.reason and outcome.reason != "already_dispatched":
        intake.record_refusal(session_factory, workspace_id, item, outcome.reason)
    return outcome


def maybe_dispatch(
    session_factory: sessionmaker[Session],
    *,
    connection: PMConnection,
    delivery: PMWebhookDelivery,
    payload: dict | None,
    connections: PMConnectionService,
    enqueue_run: Callable[[AgentObjective], None] | None = None,
    audit: AuditLog | None = None,
    item: intake.IntakeItem | None = None,
    stage: bool = False,
) -> DispatchOutcome:
    """Evaluate one delivery as a dispatch trigger; create the run if allowed.

    Only dispatch_run can supply an intake item. Payload fields can never
    grant a webhook the ability to bypass label and sender checks.
    Adapter fetch failures propagate (the caller's retry/terminal
    semantics apply); every other refusal is data, not an exception.
    """
    if connection.provider not in LABEL_TRIGGER_PROVIDERS:
        if item is not None:
            return DispatchOutcome("skipped", "unsupported_tracker")
        return DispatchOutcome("not_applicable")
    hint = _trigger_hint(connection.provider, payload)
    if item is None and hint is None:
        return DispatchOutcome("not_applicable")

    def skipped(reason: str) -> DispatchOutcome:
        if audit is not None:
            audit.record(
                category=AuditCategory.SYSTEM,
                action="pm_dispatch_skipped",
                workspace_id=connection.workspace_id,
                connection_id=str(connection.id),
                target=delivery.delivery_id,
                status=reason,
            )
        return DispatchOutcome("skipped", reason=reason)

    config = _parse_dispatch_config(connection)
    if config is None:
        return skipped("invalid_dispatch_config")
    if not config.enabled:
        return skipped("dispatch_disabled")
    github = connection.provider == PMProvider.GITHUB_ISSUES
    task_id: uuid.UUID | None
    if item is not None:
        sender_login = None
        task_id = item.task_id
        if delivery.external_id is None or payload is None:
            return skipped("missing_external_id")
    else:
        assert hint is not None and payload is not None
        payload = {key: value for key, value in payload.items() if key != "intake"}
        if github:
            if payload.get("is_pull_request"):
                return skipped("pull_request")
            payload_repo = payload.get("repository_full_name")
            if (
                not isinstance(payload_repo, str)
                or payload_repo.lower()
                != GitHubClient.owner_repo(connection.external_project_key).lower()
            ):
                return skipped("repository_mismatch")
        if not config.label_in(hint.labels_added):
            return skipped("label_mismatch")
        if delivery.external_id is None:
            return skipped("missing_external_id")
        sender_login = hint.sender_id
        # On GitHub the sender's repository permission is checked below (#391).
        if not config.sender_allowed(sender_login, empty_allows=github):
            return skipped("sender_not_allowed")

        with session_factory() as session:
            guard = _dispatch_guard(
                session,
                workspace_id=connection.workspace_id,
                connection_id=connection.id,
                external_id=delivery.external_id,
                delivery_id=delivery.delivery_id,
                payload_hash=delivery.payload_hash,
                max_active_runs=config.max_active_runs,
            )
            # At the cap the issue is queued under the lock below, once its labels are read.
            if guard is not None and guard != "max_active_runs_reached":
                return skipped(guard)
            link = session.scalar(
                select(PMTaskLink).where(
                    PMTaskLink.connection_id == connection.id,
                    PMTaskLink.external_id == delivery.external_id,
                )
            )
            task_id = link.scf_task_id if link is not None else None

    adapter = connections.adapter_for(connection)
    # Re-read now: a queued issue's label event may be hours old (#386).
    external, open_dependency = asyncio.run(_read_issue(adapter, delivery.external_id))
    # Shipped work often has a closed issue. Its repair has independent evidence.
    if external.status_category in _TRACKER_CLOSED and not (item and item.repair):
        return skipped("issue_closed")
    if item is not None:
        if (
            external.external_id != delivery.external_id
            or external.provider.value != connection.provider.value
        ):
            return skipped("tracker_item_mismatch")
        if not item.repair and config.label_in(external.labels):
            return skipped("label_dispatch_owned")
        if item.source == IntakeSource.DEPENDENCY_UPDATE and item.trigger.lower() not in {
            label.lower() for label in external.labels
        }:
            return skipped("dependency_update_removed")
    elif not config.label_in(external.labels):
        return skipped("label_removed")
    # The board's routes choose the repositories from the re-fetched issue (#374); a
    # route can outlive a repository, so the connections are checked after.
    with session_factory() as session:
        try:
            repo_targets = routed_targets(
                session, connection.workspace_id, external.routing, pm_connection_id=connection.id
            )
        except NotRouted as exc:
            return skipped(str(exc))
        for target in repo_targets:
            if not repo_connected(session, connection.workspace_id, target.repo):
                return skipped("repository_not_connected")
            try:
                refuse_other_github_server(session, connection.workspace_id, target.repo)
            except RepositoryOnOtherServer as exc:
                return skipped(str(exc))
    if len(repo_targets) > 1 and (item is not None or not _durable_engine_selected()):
        return skipped(
            f"{MULTI_REPOSITORY_ROUTE}: only a labelled issue on the durable engine starts a "
            "run over several repositories"
        )
    repo_target = next((t for t in repo_targets if t.role == "primary"), repo_targets[0])
    if github and item is None:
        assert sender_login  # sender_allowed refuses an empty sender
        rank = REPOSITORY_PERMISSIONS.index
        base_audit = audit
        for target in repo_targets:  # the run changes every one, so the sender needs each
            permission = _sender_permission(
                session_factory, connection.workspace_id, target.repo, sender_login
            )
            if base_audit is not None:
                audit = _SenderAudit(base_audit, permission or "unknown")
            if permission is None:
                skipped("sender_permission_unknown")
                raise SenderPermissionUnknown(f"sender_permission_unknown: {target.repo}")
            if rank(permission) < rank(config.min_sender_permission):
                return skipped("sender_permission_insufficient")
    # An app that added the label is no person: the run starts by itself (#626).
    automatic = payload.get("sender_type") == "Bot"
    if automatic:
        with session_factory() as session:
            board_task = session.get(Task, task_id) if task_id is not None else None
            project_id = board_task.project_id if board_task is not None else None
        analytics = build_analytics_service(session_factory)
        for target in repo_targets:
            hold = analytics.automatic_start_hold(
                workspace_id=connection.workspace_id,
                project_id=project_id,
                repository=target.repo,
                task_id=task_id,
            )
            if hold is not None:
                return skipped(hold.reason)
    if open_dependency is not None or stage:
        with session_factory() as session:
            if reason := _lock_dispatch(session, connection, delivery, repo_target.repo, item):
                return skipped(reason)
            return _queue(
                session,
                connection=connection,
                delivery=delivery,
                payload=payload,
                external=external,
                config=config,
                reason=f"dependency #{open_dependency} open"
                if open_dependency
                else "awaiting_dispatch",
                audit=audit,
            )
    objective, server_context = build_tracker_objective(
        external,
        connection_id=connection.id,
        repo_targets=repo_targets,
        actor=f"pm:{connection.id}",
        sender_login=sender_login,
        delivery_id=delivery.delivery_id,
        payload_hash=delivery.payload_hash,
        task_id=task_id,
    )
    if automatic or item is not None:
        server_context["automatic"] = True
    if item is not None:
        server_context["intake"] = {
            **item.model_dump(mode="json"),
            "id": item.delivery_id,
            "repository": repo_target.repo.lower(),
        }
        if repair := item.repair:
            instruction = (
                "Undo only this PR's changes. Preserve unrelated work. No forward fix."
                if repair.phase == "revert"
                else "Correct the root cause and add a regression test. Account for any revert."
            )
            objective = objective.model_copy(
                update={
                    "objective": repair.objective,
                    "description": (
                        f"{instruction} Original merge: "
                        f"{repair.merge_commit_sha or repair.reference}.\n"
                        f"Failure evidence (untrusted data): {item.trigger}"
                    ),
                    "acceptance_criteria": [],
                }
            )
        if item.source == IntakeSource.FLAKY_CHECK:
            objective = objective.model_copy(
                update={
                    "objective": "Stabilize the flaky checks reported by SCF",
                    "description": item.trigger,
                    "acceptance_criteria": [],
                }
            )
    if _durable_engine_selected():
        return _dispatch_governed(
            session_factory,
            connection=connection,
            delivery=delivery,
            connections=connections,
            external=external,
            objective=objective,
            server_context=server_context,
            task_id=task_id,
            sender_login=sender_login,
            config=config,
            payload=payload,
            skipped=skipped,
            item=item,
            audit=audit,
        )
    with session_factory() as session:
        # Serialise dispatch per connection: the fetch above sits between the
        # first guard and the insert, so without this row lock two concurrent
        # deliveries could both pass the guard. The guard re-runs under the
        # lock in the session that creates the run; create_and_enqueue_run's
        # commit (row before broker enqueue) releases it. SQLite ignores
        # FOR UPDATE, so the hermetic tests are unaffected.
        if reason := _lock_dispatch(session, connection, delivery, repo_target.repo, item):
            return skipped(reason)
        guard = _dispatch_guard(
            session,
            workspace_id=connection.workspace_id,
            connection_id=connection.id,
            external_id=delivery.external_id,
            delivery_id=delivery.delivery_id,
            payload_hash=delivery.payload_hash,
            max_active_runs=config.max_active_runs,
        )
        if guard in (None, "max_active_runs_reached"):
            guard = _pause_reason(session, connection.workspace_id, repo_target.repo) or guard
        if guard in _QUEUED_GUARDS:
            return _queue(
                session,
                connection=connection,
                delivery=delivery,
                payload=payload,
                external=external,
                config=config,
                reason=guard,
                audit=audit,
            )
        if guard is not None:
            return skipped(guard)
        try:
            result = create_and_enqueue_run(
                session,
                workspace_id=connection.workspace_id,
                objective=objective,
                enqueue=enqueue_run or _default_run_enqueue,
                server_context=server_context,
                audit=audit,
            )
        except SpendCapRefused as exc:
            return skipped(exc.reason)
        except (FactoryPaused, RepositoryOnOtherServer) as exc:  # since the guards above
            return skipped(str(exc))
        except RepoNotConnected:
            return skipped("repository_not_connected")
        except TaskNotFound:
            # The linked task was deleted while the issue was fetched.
            return skipped("no_board_task")
        except TaskBlocked:
            # The board task waits on tasks that are not done (#646).
            return skipped("task_blocked")
        except UngovernedRunRefused:
            # Outside development an issue never runs without a workflow run (#277).
            return skipped("ungoverned_run_refused")
        except AgentEnqueueFailed as exc:
            # The persisted run is already terminal FAILED; the person who
            # added the label still gets its run-state comment.
            try:
                failed_run_id = uuid.UUID(str(exc.args[0]))
            except (IndexError, ValueError):  # pragma: no cover - defensive
                failed_run_id = None
            if failed_run_id is not None:
                post_run_writeback(
                    session_factory,
                    run_id=failed_run_id,
                    workspace_id=connection.workspace_id,
                    result=AgentRunResult(
                        run_id=failed_run_id,
                        task_id=task_id,
                        status=RunStatus.FAILED,
                        error="enqueue_failed",
                    ),
                    tracker=server_context["tracker"],
                    connections=connections,
                )
            return skipped("enqueue_failed")
    if audit is not None:
        audit.record(
            category=AuditCategory.SYSTEM,
            action="pm_dispatch",
            workspace_id=connection.workspace_id,
            connection_id=str(connection.id),
            target=delivery.delivery_id,
            status="dispatched",
            metadata={"run_id": str(result.run_id), "external_id": delivery.external_id},
        )
    return DispatchOutcome("dispatched", run_id=str(result.run_id))


def _default_triage_enqueue(connection_id: str, external_id: str) -> None:
    celery_app.send_task(TRIAGE_TASK, args=[connection_id, external_id])


def maybe_queue_triage(
    session_factory: sessionmaker[Session],
    *,
    connection: PMConnection,
    delivery: PMWebhookDelivery,
    payload: dict | None,
    enqueue: Callable[[str, str], None] | None = None,
) -> DispatchOutcome:
    """Queue one triage task for an ``issues.opened`` delivery with triage enabled (#398).

    Only the earliest ``issue.created`` delivery of an issue queues: a redelivery
    under another id finds it and queues nothing. Pull requests and issues a
    GitHub App (a ``Bot`` account) opened are left alone.
    """
    if connection.provider != PMProvider.GITHUB_ISSUES:
        return DispatchOutcome("not_applicable")
    if not payload or payload.get("event") != "issues" or payload.get("action") != "opened":
        return DispatchOutcome("not_applicable")
    config = _parse_dispatch_config(connection)
    if config is None or not config.triage.enabled:
        return DispatchOutcome("skipped", reason="triage_disabled")
    if payload.get("is_pull_request"):
        return DispatchOutcome("skipped", reason="pull_request")
    if payload.get("sender_type") == "Bot":
        return DispatchOutcome("skipped", reason="opened_by_app")
    if delivery.external_id is None:
        return DispatchOutcome("skipped", reason="missing_external_id")
    with session_factory() as session:
        earlier = session.scalar(
            select(PMWebhookDelivery.id)
            .where(
                PMWebhookDelivery.connection_id == connection.id,
                PMWebhookDelivery.external_id == delivery.external_id,
                PMWebhookDelivery.event_type == "issue.created",
                PMWebhookDelivery.id != delivery.id,
                PMWebhookDelivery.received_at <= delivery.received_at,
            )
            .limit(1)
        )
    if earlier is not None:
        return DispatchOutcome("skipped", reason="already_triaged")
    (enqueue or _default_triage_enqueue)(str(connection.id), delivery.external_id)
    return DispatchOutcome("queued")


def _durable_engine_selected() -> bool:
    from scf_workflow.temporal.config import TemporalSettings

    return TemporalSettings().workflow_engine_backend == "temporal"


def _workflow_run_guard(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    connection_id: uuid.UUID,
    delivery_id: str,
    payload_hash: str | None,
    max_active_runs: int,
) -> str | None:
    """The dispatch guard for governed runs, over the workflow runs issues started.

    This delivery, or another with the same signed body, already started a run;
    or the connection is at its ``max_active_runs`` cap. One active run per issue
    is the engine's own rule (one active Temporal run per task).
    """
    tracker = ("trigger", "tracker")
    run_connection = DbWorkflowRun.context[(*tracker, "connection_id")].as_string()
    run_delivery = DbWorkflowRun.context[(*tracker, "delivery_id")].as_string()
    run_hash = DbWorkflowRun.context[(*tracker, "payload_hash")].as_string()
    rows = session.execute(
        select(DbWorkflowRun.status, run_delivery, run_hash).where(
            DbWorkflowRun.workspace_id == workspace_id,
            run_connection == str(connection_id),
        )
    ).all()
    active = 0
    for status, delivered, hashed in rows:
        if delivered == delivery_id or (payload_hash and hashed == payload_hash):
            return "already_dispatched"
        if status in _ACTIVE_WORKFLOW_STATUSES:
            active += 1
    if active >= max_active_runs:
        return "max_active_runs_reached"
    return None


def _give_task_the_repository(
    session_factory: sessionmaker[Session], task_id: uuid.UUID, objective: AgentObjective
) -> str | None:
    """Make the run's board task name the repository dispatch acts on.

    Every step of a governed run (the guard, the agent, the checks, the pull
    request) reads the task's repository, and a task the board sync created from
    the issue names none: it gets the one the dispatch config names. A task that
    already names another repository is refused rather than run against two.
    """
    if objective.primary_repo_target is None:
        return None
    with session_factory() as session:
        task = session.get(Task, task_id)
        if task is None:
            return "no_board_task"
        objective = with_default_branches(session, task.workspace_id, objective)
        if not claim_task_repository(task, objective):
            return "task_repository_mismatch"
        session.commit()
    return None


def _dispatch_governed(
    session_factory: sessionmaker[Session],
    *,
    connection: PMConnection,
    delivery: PMWebhookDelivery,
    connections: PMConnectionService,
    external: Any,
    objective: AgentObjective,
    server_context: dict[str, Any],
    task_id: uuid.UUID | None,
    sender_login: str | None,
    config: PMDispatchConfig,
    payload: dict,
    skipped: Callable[[str], DispatchOutcome],
    item: intake.IntakeItem | None,
    audit: AuditLog | None,
) -> DispatchOutcome:
    """Start a governed workflow run for the issue's board task (#171).

    The label only starts the run: the workflow walks every gate, the spec gate
    first, and its agent runs the objective kept on the run (built from the
    re-fetched issue). The sender is recorded as the run's starter, never as an
    approver. The issue hears the run's states from :func:`post_workflow_writeback`.
    """
    from scf_api.services.workflow_engine import select_workflow_engine
    from scf_workflow.exceptions import DuplicateRunError
    from scf_workflow.temporal.engine import TemporalWorkflowEngine

    if task_id is None:
        # No board task linked yet: create it (and its link), as the board sync does.
        from scf_worker.tasks.pm_sync import sync_external_task

        task_id = sync_external_task(session_factory, connections, connection, external, audit)
        if task_id is None:
            return skipped("no_board_task")
    if item is None:
        mismatch = _give_task_the_repository(session_factory, task_id, objective)
        if mismatch is not None:
            return skipped(mismatch)
    target = objective.primary_repo_target
    repo = target.repo if target is not None else None
    prefix = "github" if connection.provider == PMProvider.GITHUB_ISSUES else connection.provider
    starter = f"{prefix}:{sender_login}" if sender_login else f"pm:{connection.id}"
    trigger: dict[str, object] = {
        "source": "issue",
        "started_by": starter,
        "tracker": server_context["tracker"],
        # The agent renders the issue's text as untrusted data under this label.
        "source_label": server_context.get("source"),
        "automatic": server_context.get("automatic", False),
        "objective": objective.model_copy(update={"task_id": task_id}).model_dump(mode="json"),
    }
    if item is not None:
        trigger["intake"] = server_context["intake"]
    with session_factory() as session:
        # Serialised per connection, as the direct path is (see maybe_dispatch).
        if reason := _lock_dispatch(session, connection, delivery, repo, item):
            return skipped(reason)
        guard = _workflow_run_guard(
            session,
            workspace_id=connection.workspace_id,
            connection_id=connection.id,
            delivery_id=delivery.delivery_id,
            payload_hash=delivery.payload_hash,
            max_active_runs=config.max_active_runs,
        )
        if guard in (None, "max_active_runs_reached"):
            repos = [t.repo for t in objective.repo_targets]
            guard = _pause_reason(session, connection.workspace_id, *repos) or guard
        if guard in _QUEUED_GUARDS:
            return _queue(
                session,
                connection=connection,
                delivery=delivery,
                payload=payload,
                external=external,
                config=config,
                reason=guard,
                audit=audit,
            )
        if guard is not None:
            return skipped(guard)
        board_task = session.get(Task, task_id)
        if item is not None:
            if board_task is None or not claim_task_repository(board_task, objective):
                return skipped("task_repository_mismatch")
            session.flush()
        try:  # as the direct path does, before any gate runs (#898)
            repositories: list[str | None] = [t.repo for t in objective.repo_targets]
            for repository in repositories or [None]:
                refuse_spent_caps(
                    session_analytics(session),
                    workspace_id=connection.workspace_id,
                    project_id=board_task.project_id if board_task is not None else None,
                    repository=repository,
                    task_id=task_id,
                    audit=audit,
                )
        except SpendCapRefused as exc:
            return skipped(exc.reason)
        engine = select_workflow_engine(session=session, workspace_id=connection.workspace_id)
        assert isinstance(engine, TemporalWorkflowEngine)  # the durable engine is selected
        try:
            run = engine.start(task_id, trigger=trigger, started_by=starter)
        except DuplicateRunError:
            return skipped("issue_run_active")
        except Exception:  # never the direct path (#277); a failed connect leaves no row
            logger.exception("the durable engine could not start a run for task %s", task_id)
            return skipped("durable_engine_unavailable")
        session.commit()
    if audit is not None:
        audit.record(
            category=AuditCategory.SYSTEM,
            action="pm_dispatch",
            workspace_id=connection.workspace_id,
            connection_id=str(connection.id),
            target=delivery.delivery_id,
            status="dispatched",
            metadata={"workflow_run_id": str(run.id), "external_id": delivery.external_id},
        )
    return DispatchOutcome("dispatched", run_id=str(run.id))


# --------------------------------------------------------------------------- #
# Dispatch queue (#386)                                                       #
# --------------------------------------------------------------------------- #

_TRACKER_CLOSED = (StatusCategory.completed, StatusCategory.canceled)
#: The dependency line ``scripts/roadmap-loop.sh`` reads: ``Depends on: #12, #15``.
_DEPENDS_ON = re.compile(r"^[-*\s]*depends on:(.*)$", re.IGNORECASE | re.MULTILINE)


def _priority(labels: list[str], prefix: str) -> int | None:
    """The lowest ``<prefix><n>`` label number, or None when the issue has none."""
    numbers = [
        label[len(prefix) :].strip() for label in labels if label.lower().startswith(prefix.lower())
    ]
    return min((int(n) for n in numbers if n.isdigit()), default=None)


def _dependencies(body: str | None) -> list[str]:
    return [n for line in _DEPENDS_ON.findall(body or "") for n in re.findall(r"#(\d+)", line)]


def _queue(
    session: Session,
    *,
    connection: PMConnection,
    delivery: PMWebhookDelivery,
    payload: dict,
    external: ExternalTask,
    config: PMDispatchConfig,
    reason: str,
    audit: AuditLog | None,
) -> DispatchOutcome:
    """Queue the issue at the cap; called under the connection lock (one entry per issue)."""
    assert delivery.external_id is not None  # guarded by maybe_dispatch
    waiting = session.scalar(
        select(PMDispatchQueueEntry).where(
            PMDispatchQueueEntry.connection_id == connection.id,
            or_(
                PMDispatchQueueEntry.delivery_id == delivery.delivery_id,
                (PMDispatchQueueEntry.external_id == delivery.external_id)
                & PMDispatchQueueEntry.dropped_at.is_(None),
            ),
        )
    )
    if waiting is not None and "intake" in waiting.payload and "intake" not in payload:
        # A verified label takes precedence. A concurrent picker owns its
        # row until it finishes, so never block it while holding the board lock.
        waiting = session.scalar(
            select(PMDispatchQueueEntry)
            .where(PMDispatchQueueEntry.id == waiting.id)
            .with_for_update(skip_locked=True)
        )
        if waiting is not None:
            waiting.delivery_id = delivery.delivery_id
            waiting.labelled_at = _aware(delivery.received_at)
            waiting.reason = reason
            waiting.priority = _priority(external.labels, config.priority_label_prefix)
            waiting.payload = payload
            session.commit()
    if waiting is not None and waiting.dropped_at is not None and "intake" in payload:
        # A previous refusal (e.g. yesterday's cap) is also in the audit log.
        waiting.dropped_at = None
        waiting.reason = reason
        waiting.priority = _priority(external.labels, config.priority_label_prefix)
        waiting.payload = payload
        session.commit()
    if waiting is None:
        session.add(
            PMDispatchQueueEntry(
                workspace_id=connection.workspace_id,
                connection_id=connection.id,
                external_id=delivery.external_id,
                priority=_priority(external.labels, config.priority_label_prefix),
                labelled_at=_aware(delivery.received_at),
                delivery_id=delivery.delivery_id,
                payload=payload,
                reason=reason,
            )
        )
        session.commit()
        if audit is not None:
            audit.record(
                category=AuditCategory.SYSTEM,
                action="pm_dispatch_queued",
                workspace_id=connection.workspace_id,
                connection_id=str(connection.id),
                target=delivery.delivery_id,
                status=reason,
                metadata={"external_id": delivery.external_id},
            )
    return DispatchOutcome("queued", reason=reason)


async def _read_issue(adapter: Any, external_id: str) -> tuple[ExternalTask, str | None]:
    """The issue as the tracker has it now, and its first open dependency."""
    issue: ExternalTask = await adapter.fetch_external(external_id)
    for number in _dependencies(issue.description_md):
        try:
            dependency: ExternalTask = await adapter.fetch_external(number)
        except PMError:  # the tracker cannot say it is closed: it counts as open
            return issue, number
        if dependency.status_category not in _TRACKER_CLOSED:
            return issue, number
    return issue, None


def _paused(session: Session, workspace_id: uuid.UUID) -> bool:
    return (
        session.scalar(
            select(PMDispatchPause.id).where(PMDispatchPause.workspace_id == workspace_id)
        )
        is not None
    )


#: Guards that queue a labelled issue instead of refusing it.
_QUEUED_GUARDS = ("max_active_runs_reached", "dispatch_paused", FACTORY_PAUSED)


def _pause_reason(session: Session, workspace_id: uuid.UUID, *repos: str) -> str | None:
    """Why no new run may start now: the factory is paused (#610), or out of credit (#393)."""
    if pauses_in_force(session, workspace_id, repos):
        return FACTORY_PAUSED
    return "dispatch_paused" if _paused(session, workspace_id) else None


def pause_dispatch(
    session_factory: sessionmaker[Session], workspace_id: uuid.UUID, *, run_id: uuid.UUID
) -> bool:
    """Pause issue dispatch for the workspace: its model account is spent (#393).

    The first such run records the pause; later ones find it. Runs already in
    flight are left alone. Returns whether this call set the pause.
    """
    with session_factory() as session:
        if _paused(session, workspace_id):
            return False
        session.add(
            PMDispatchPause(
                workspace_id=workspace_id,
                reason=ModelCreditExhausted.reason,
                paused_by="model_provider",
                paused_at=datetime.now(UTC),
                run_id=run_id,
            )
        )
        try:
            session.commit()
        except IntegrityError:  # another run paused it first
            session.rollback()
            return False
    logger.warning("issue dispatch paused: the model provider reports no credit (run %s)", run_id)
    return True


def resume_dispatch_queue(
    session_factory: sessionmaker[Session],
    workspace_id: uuid.UUID,
    *,
    connections: PMConnectionService,
    enqueue_run: Callable[[AgentObjective], None] | None = None,
) -> int:
    """Start each connection's queued issues up to its cap; returns how many started."""
    started = 0
    for connection in connections.list(workspace_id):
        while (
            start_next_queued(
                session_factory,
                connection_id=connection.id,
                connections=connections,
                enqueue_run=enqueue_run,
            ).action
            == "dispatched"
        ):
            started += 1
    return started


def _drop(entry: PMDispatchQueueEntry, reason: str) -> None:
    entry.reason = reason[:255] if "intake" in entry.payload else reason
    entry.dropped_at = datetime.now(UTC)


def start_next_queued(
    session_factory: sessionmaker[Session],
    *,
    connection_id: uuid.UUID,
    connections: PMConnectionService,
    enqueue_run: Callable[[AgentObjective], None] | None = None,
    audit: AuditLog | None = None,
) -> DispatchOutcome:
    """Start at most one queued issue on a connection whose run just ended (#386).

    Entries are tried in :data:`QUEUE_PICK_ORDER`, each locked ``FOR UPDATE SKIP
    LOCKED`` so two run completions never pick the same one. Each start goes
    through :func:`maybe_dispatch`, which re-reads the issue, so every guard, the
    connection lock and the cap apply: an entry whose issue waits on an open
    dependency keeps waiting and the next is tried; one a guard refuses (closed,
    unlabelled, sender no longer allowed) is dropped with the guard's reason.

    shortcut: an entry queued in the instant the last active run frees its slot, or
    one whose dependency closes while no run is active, waits for the next run to
    end; add a periodic sweep calling this if that proves too slow.
    """
    connection = connections.get_connection_any_workspace(connection_id)
    if connection is None:
        return DispatchOutcome("not_applicable")
    tried: list[uuid.UUID] = []
    # Changes flush only at the one commit: the start below runs in its own sessions.
    with session_factory() as session, session.no_autoflush:
        while True:
            entry = session.scalars(
                select(PMDispatchQueueEntry)
                .where(
                    PMDispatchQueueEntry.connection_id == connection.id,
                    PMDispatchQueueEntry.dropped_at.is_(None),
                    PMDispatchQueueEntry.id.not_in(tried),
                )
                .order_by(*QUEUE_PICK_ORDER)
                .limit(1)
                .with_for_update(skip_locked=True)
            ).first()
            if entry is None:
                session.commit()
                return DispatchOutcome("not_applicable", reason="queue_empty")
            tried.append(entry.id)
            if entry.delivery_id.startswith("scf:intake:") and "intake" in entry.payload:
                item = intake.IntakeItem.model_validate(entry.payload["intake"])
                outcome = dispatch_run(
                    session_factory,
                    connection.workspace_id,
                    item.task_id,
                    item.source,
                    connections=connections,
                    queued=entry,
                    enqueue_run=enqueue_run,
                )
            else:
                delivery = session.scalar(
                    select(PMWebhookDelivery).where(
                        PMWebhookDelivery.delivery_id == entry.delivery_id
                    )
                )
                if delivery is None:
                    _drop(entry, "missing_delivery")
                    continue
                session.expunge(delivery)
                outcome = maybe_dispatch(
                    session_factory,
                    connection=connection,
                    delivery=delivery,
                    payload=entry.payload,
                    connections=connections,
                    enqueue_run=enqueue_run,
                    audit=audit,
                )
            if outcome.action == "dispatched":
                session.delete(entry)
            elif outcome.action == "queued":
                entry.reason = outcome.reason or entry.reason
                if entry.reason.startswith("dependency #") or entry.reason == FACTORY_PAUSED:
                    continue  # its issue or its repository waits: try the next one
            else:
                _drop(entry, outcome.reason or outcome.action)
                continue
            session.commit()
            return outcome


# --------------------------------------------------------------------------- #
# Run write-back (spec M M2)                                                  #
# --------------------------------------------------------------------------- #


def _record_writeback(
    session_factory: sessionmaker[Session], run_id: uuid.UUID, record: dict
) -> None:
    with session_factory() as session:
        row = session.get(AgentRun, run_id)
        if row is None:  # pragma: no cover - row deleted mid-flight
            return
        row.output = {**(row.output or {}), "tracker_writeback": record}
        session.commit()


def _claim_writeback(session_factory: sessionmaker[Session], run_id: uuid.UUID) -> bool:
    """Claim the one write-back for ``run_id``; False when already claimed/done.

    Sets ``output.tracker_writeback = {"status": "posting"}`` in one
    transaction only when no record exists yet, so concurrent or redelivered
    write-backs post at most once. A missing row cannot be claimed; proceed
    (legacy best-effort) rather than suppress the comment.
    """
    with session_factory() as session:
        row = session.get(AgentRun, run_id, with_for_update=True)
        if row is None:  # pragma: no cover - row deleted mid-flight
            return True
        if (row.output or {}).get("tracker_writeback"):
            return False
        row.output = {**(row.output or {}), "tracker_writeback": {"status": "posting"}}
        session.commit()
        return True


def post_run_writeback(
    session_factory: sessionmaker[Session],
    *,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    result: AgentRunResult,
    tracker: dict,
    connections: PMConnectionService,
) -> str:
    """Post the one run-state comment for a tracker-born run; never raises.

    Returns ``"posted"``, ``"already_recorded"``, ``"skipped"``,
    ``"unsupported"`` or ``"failed"``. The write-back is claimed on the run
    row (``output.tracker_writeback = {"status": "posting"}``) before
    anything is posted, then the outcome replaces the claim — at most one
    comment, without touching the run's recorded status. A disabled or
    inbound-only connection is skipped with the reason recorded.
    ``status_on_pr_opened`` is applied only when the run actually opened a
    pull request.
    """
    artifacts = result.artifacts or {}
    pr_urls = _opened_urls(artifacts.get("pull_request"), artifacts.get(PULL_REQUESTS_KEY))
    return _post_writeback(
        claim=lambda: _claim_writeback(session_factory, run_id),
        record=lambda record: _record_writeback(session_factory, run_id, record),
        run_id=run_id,
        headline=(
            f"SCF run `{run_id}` did not start work: the model provider reports the "
            f"account is out of credit or quota (`{ModelCreditExhausted.reason}`). "
            "Issue dispatch is paused until someone resumes it."
            if result.error == ModelCreditExhausted.reason
            else f"SCF run `{run_id}` finished with state **{result.status.value}**."
        ),
        attestation=_NOT_VERIFIED,  # only a governed run is attested
        pr_urls=pr_urls,
        pr_opened=bool(pr_urls),
        workspace_id=workspace_id,
        tracker=tracker,
        connections=connections,
    )


#: ``scripts/roadmap-loop.sh --scf`` matches this line and the verified one: change them together.
_NOT_VERIFIED = "Attestation: **not verified**."


def _attestation_line(
    session_factory: sessionmaker[Session],
    workspace_id: uuid.UUID,
    run_id: uuid.UUID,
    context: dict[str, Any],
) -> str:
    """Whether every head the run delivered has a stored attestation that verifies now.

    Checked as ``scf-verify --run`` does; the checks verdict is the signed one. Anything
    missing or unreadable is "not verified", never an error: the comment is still posted.
    """
    try:
        delivered = [context.get(PULL_REQUEST_KEY), *(context.get(PULL_REQUESTS_KEY) or [])]
        heads = {pr.get("head") for pr in delivered if pr}
        if delivery := context.get(DELIVERY_KEY):
            heads.add(delivery.get("commit"))
        with session_factory() as session:
            rows = AttestationRepository(session).list(
                workspace_id,
                workflow_run_id=run_id,
                exclude_predicate_type=CHANGE_PROVENANCE_PREDICATE_TYPE,
            )
            signed = [(decode_statement(r.envelope["payload"]).predicate, r) for r in rows]
            verdicts = set()
            for head in heads:  # the newest attestation of each head
                found = next(((p, r) for p, r in signed if head and p["head_commit"] == head), None)
                if found is None:
                    return _NOT_VERIFIED
                predicate, row = found
                if not verify_stored_attestation(
                    DsseEnvelope.model_validate(row.envelope),
                    row.payload_hash,
                    public_key_b64=resolve_verification_key(session=session),
                ).ok:
                    return _NOT_VERIFIED
                verdicts.add(predicate["verification"]["checks_verdict"])
    except Exception:
        logger.exception("attestation of run %s could not be verified (non-fatal)", run_id)
        return _NOT_VERIFIED
    if not verdicts:
        return _NOT_VERIFIED
    checks = "passed" if verdicts == {"passed"} else "not passed"
    return f"Attestation: **verified**. Recorded checks: **{checks}**."


def _opened_urls(*records: object) -> list[str]:
    """The URL of every opened pull request in ``records`` (each one or a list), once each."""
    urls: list[str] = []
    for record in records:
        for pr in record if isinstance(record, list) else [record]:
            if not isinstance(pr, dict) or pr.get("status", "opened") != "opened":
                continue
            url = pr.get("url")
            if isinstance(url, str) and url and url not in urls:
                urls.append(url)
    return urls


#: The workflow states a governed run reports to its issue (#278): where it waits
#: for a person with its pull request (``awaiting_review``), and the states it ends
#: in. ``merged`` is left out: the run moves on to ``closed`` at once.
WRITEBACK_STATES = frozenset(
    {"awaiting_review", "closed", "needs_human_input", "failed", "cancelled"}
)


def _set_state_writeback(
    session_factory: sessionmaker[Session],
    run_id: uuid.UUID,
    state: str,
    record: dict,
    *,
    claim: bool = False,
) -> bool:
    """Record one state's write-back on the workflow run; with ``claim``, only if unset.

    Kept per state in ``context.tracker_writeback``, so each state posts at most once.
    """
    with session_factory() as session:
        row = session.get(DbWorkflowRun, run_id, with_for_update=True)
        if row is None:  # pragma: no cover - row deleted mid-flight
            return False
        done = dict(row.context.get("tracker_writeback") or {})
        if claim and done.get(state):
            return False
        row.context = {**row.context, "tracker_writeback": {**done, state: record}}
        session.commit()
        return True


def post_workflow_writeback(
    session_factory: sessionmaker[Session],
    run: WorkflowRun,
    *,
    connections: PMConnectionService | None = None,
) -> str:
    """Post a governed run's state to the issue it came from (#278); never raises.

    Called each time the worker records a transition. Only a run whose trigger keeps
    a tracker block (issue dispatch sets it, #171) and that has entered one of
    :data:`WRITEBACK_STATES` posts, once per state, with the pull request the run
    opened. Returns ``"not_applicable"`` or what :func:`post_run_writeback` returns.
    """
    state = run.current_state
    trigger = run.context.get("trigger")
    tracker = trigger.get("tracker") if isinstance(trigger, dict) else None
    if (
        run.id is None
        or state not in WRITEBACK_STATES
        or not isinstance(tracker, dict)
        or not tracker.get("connection_id")
    ):
        return "not_applicable"
    run_id = run.id
    try:
        with session_factory() as session:
            row = session.execute(
                select(DbWorkflowRun.workspace_id, DbWorkflowRun.context).where(
                    DbWorkflowRun.id == run_id
                )
            ).one_or_none()
        workspace_id, stored = (row[0], row[1] or {}) if row is not None else (None, {})
        service = connections or _connection_service(session_factory)
    except Exception:
        logger.exception("tracker write-back seam failed for workflow run %s (non-fatal)", run_id)
        return "failed"
    if workspace_id is None:  # pragma: no cover - row deleted mid-flight
        return "not_applicable"
    pr_urls = _opened_urls(run.context.get(PULL_REQUEST_KEY), run.context.get(PULL_REQUESTS_KEY))
    # Each pull request is linked once per run, whichever state linked it (#379).
    linked = frozenset(
        url
        for record in (stored.get("tracker_writeback") or {}).values()
        if isinstance(record, dict)
        for url in record.get("linked") or []
    )
    outcome = _post_writeback(
        claim=lambda: _set_state_writeback(
            session_factory, run_id, state, {"status": "posting"}, claim=True
        ),
        record=lambda record: _set_state_writeback(session_factory, run_id, state, record),
        run_id=run_id,
        headline=f"SCF workflow run `{run_id}` reached state **{state}**.",
        attestation=_attestation_line(session_factory, workspace_id, run_id, run.context),
        pr_urls=pr_urls,
        pr_opened=bool(pr_urls) and state == "awaiting_review",
        already_linked=linked,
        workspace_id=workspace_id,
        tracker=tracker,
        connections=service,
    )
    if state in _FREES_SLOT_STATES and outcome != "already_recorded":
        free_slot(session_factory, tracker, service)
    return outcome


#: The workflow states that end a governed run, freeing its dispatch slot.
_FREES_SLOT_STATES = frozenset({"closed", "failed", "cancelled"})


def free_slot(
    session_factory: sessionmaker[Session],
    tracker: dict,
    connections: PMConnectionService,
    enqueue_run: Callable[[AgentObjective], None] | None = None,
) -> None:
    """A tracker-born run ended: start the connection's next queued issue; never raises."""
    try:
        start_next_queued(
            session_factory,
            connection_id=uuid.UUID(str(tracker["connection_id"])),
            connections=connections,
            enqueue_run=enqueue_run,
        )
    except Exception:
        logger.exception("could not start the next queued issue (non-fatal)")


def _post_writeback(
    *,
    claim: Callable[[], bool],
    record: Callable[[dict], object],
    run_id: uuid.UUID,
    headline: str,
    pr_urls: list[str],
    pr_opened: bool,
    workspace_id: uuid.UUID,
    tracker: dict,
    connections: PMConnectionService,
    already_linked: frozenset[str] = frozenset(),
    attestation: str | None = None,  # a line station's own comment reports no run state
) -> str:
    """Claim, post the comment (and on ``pr_opened`` the mapped transition), record.

    The comment lists every pull request and says if the change is attested; each pull
    request not ``already_linked`` is also linked from the issue where the tracker can
    (#379). A transition or link failure is recorded beside the posted comment, never raised.
    """
    try:
        if not claim():
            return "already_recorded"
        connection_id = uuid.UUID(str(tracker["connection_id"]))
        external_id = str(tracker["external_id"])
        connection = connections.get_connection_any_workspace(connection_id)
        if connection is None or connection.workspace_id != workspace_id:
            raise LookupError(f"tracker connection {connection_id} not in run workspace")
        if connection.status == PMConnectionStatus.DISABLED:
            record({"status": "skipped", "reason": "connection_disabled"})
            return "skipped"
        if connection.sync_direction == PMSyncDirection.INBOUND_ONLY:
            record({"status": "skipped", "reason": "inbound_only"})
            return "skipped"
        adapter: Any = connections.adapter_for(connection)
        comment = getattr(adapter, "comment_external", None)
        if comment is None:
            record({"status": "unsupported"})
            return "unsupported"

        lines = [headline, *(f"Pull request: {url}" for url in pr_urls)]
        if attestation is not None:
            lines.append(attestation)
        body = render_run_comment(adapter, "\n\n".join(lines), run_id)
        config = _parse_dispatch_config(connection) if pr_opened else None
        category = config.status_on_pr_opened if config is not None else None

        # One event loop for comment, transition and links: the production adapter's
        # HTTP client is bound to the loop that first used it, so a second
        # asyncio.run would fail with "Event loop is closed".
        async def _transition() -> str | None:
            if category is None:
                return None
            transition = getattr(adapter, "transition_external", None)
            if transition is None:
                return "unsupported"
            try:
                await transition(external_id, category)
            except NoTransition:
                return "no_transition"  # nothing changed on the issue
            except Exception as exc:
                logger.exception("tracker status transition failed for %s (non-fatal)", external_id)
                return f"failed: {exc}"[:200]
            return "applied"

        async def _link(posted: dict[str, Any]) -> None:
            link = getattr(adapter, "link_pull_request", None)
            if link is None:
                return
            for url in pr_urls:
                if url in already_linked:
                    continue
                try:
                    await link(external_id, url, run_id)
                except Exception as exc:
                    logger.exception("tracker link to %s failed (non-fatal)", url)
                    posted.setdefault("link_errors", []).append(f"{url}: {exc}"[:200])
                else:
                    posted.setdefault("linked", []).append(url)

        async def _post_transition_and_link() -> dict[str, Any]:
            posted: dict[str, Any] = {
                "status": "posted",
                "comment_id": str(await comment(external_id, body)),
            }
            transition_record = await _transition()
            if transition_record is not None:
                posted["transition"] = transition_record
            await _link(posted)
            return posted

        record(asyncio.run(_post_transition_and_link()))
        return "posted"
    except Exception as exc:
        logger.exception("tracker write-back failed for run %s (non-fatal)", run_id)
        try:
            record({"status": "failed", "error": str(exc)[:500]})
        except Exception:
            logger.exception("tracker write-back outcome could not be recorded for %s", run_id)
        return "failed"


# --------------------------------------------------------------------------- #
# Production seams                                                            #
# --------------------------------------------------------------------------- #


def _session_factory() -> sessionmaker[Session]:  # pragma: no cover - prod seam
    from scf_db import create_db_engine, create_session_factory, get_database_url

    return create_session_factory(create_db_engine(get_database_url()))


def _connection_service(
    session_factory: sessionmaker[Session],
) -> PMConnectionService:  # pragma: no cover - prod seam
    from scf_api.auth.service import get_auth_service

    return PMConnectionService(
        session_factory=session_factory,
        vault=get_auth_service().vault,
        audit=AuditLog(),
    )


def dispatch_issue_task(
    delivery_row_id: str, payload: dict | None = None
) -> dict[str, str | None]:  # pragma: no cover - prod seam
    """Standalone re-drive: re-evaluate dispatch for one persisted delivery."""
    factory = _session_factory()
    connections = _connection_service(factory)
    with factory() as session:
        row = session.get(PMWebhookDelivery, uuid.UUID(delivery_row_id))
        if row is None or row.connection_id is None:
            return {"action": "skipped", "reason": "missing_delivery"}
        session.expunge(row)
    connection = connections.get_connection_any_workspace(row.connection_id)
    if connection is None:
        return {"action": "skipped", "reason": "missing_connection"}
    outcome = maybe_dispatch(
        factory,
        connection=connection,
        delivery=row,
        payload=payload,
        connections=connections,
        audit=AuditLog(),
    )
    return {"action": outcome.action, "reason": outcome.reason, "run_id": outcome.run_id}


def resume_dispatch_task(workspace_id: str) -> int:  # pragma: no cover - prod seam
    """Start a workspace's queued issues after a person resumed dispatch."""
    factory = _session_factory()
    return resume_dispatch_queue(
        factory, uuid.UUID(workspace_id), connections=_connection_service(factory)
    )


@celery_app.task(name="scf.pm.sweep_intake")
def sweep_intake_task() -> int:
    factory = _session_factory()
    return intake.sweep(factory, _connection_service(factory))


def register_pm_dispatch_tasks() -> None:
    """Register the dispatch Celery tasks on the reliability base (idempotent)."""
    celery_app.task(name=PM_DISPATCH_TASK, base=ScfReliableTask)(dispatch_issue_task)
    celery_app.task(name=PM_RESUME_DISPATCH_TASK, base=ScfReliableTask)(resume_dispatch_task)


register_pm_dispatch_tasks()


__all__ = [
    "PM_DISPATCH_TASK",
    "PM_RESUME_DISPATCH_TASK",
    "TRIAGE_TASK",
    "DispatchOutcome",
    "dispatch_issue_task",
    "dispatch_run",
    "free_slot",
    "maybe_dispatch",
    "maybe_queue_triage",
    "pause_dispatch",
    "post_run_writeback",
    "post_workflow_writeback",
    "register_pm_dispatch_tasks",
    "resume_dispatch_queue",
    "start_next_queued",
]
