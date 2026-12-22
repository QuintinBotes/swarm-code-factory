"""Automatic integration of low-risk agent changes (#195, spec 004 FR-016 to FR-022).

* :class:`AutoIntegrationDispatcher` is the ``AUTO_MERGE`` port of the automation
  executor. It resolves a board task to the one open pull request an agent run
  opened for it, checks that the change is eligible (:func:`eligibility_gaps`) and
  finds the repository's standing authorisation; the executor holds the change for
  a person when none stands. An eligible change goes to its repository's queue.
* :class:`IntegrationQueue` is the one interface a queue is used through;
  :func:`select_queue` picks the implementation for a repository and target
  branch. SCF's own, :class:`ScfIntegrationQueue`, stores entries in
  ``integration_queue_entry``; :class:`NativeIntegrationQueue` stores them there
  too, marked ``native``, for a branch whose host runs its own queue (#259).
* :func:`process_queue_step` advances the oldest active entry of one repository
  and target branch, under a row lock: it brings the branch up to the target's
  head, confirms the checks on the resulting head, and integrates it at that head.
  Native entries are instead handed to the host's queue and followed there.

Every host call uses a token minted for the one repository with only the
permissions the step needs, from the workspace's own credentials (#186).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, Literal, Protocol, cast

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services.attestation_service import attestation_for
from scf_api.services.auto_approver import pre_build_estimate
from scf_api.services.automation_actions import standing_authorisation
from scf_api.services.change_outcomes import integration_on_host
from scf_api.services.factory_pause import FACTORY_PAUSED
from scf_api.services.workflow_engine import select_workflow_engine
from scf_board.automation import ActionContext, MergeCheck
from scf_contracts import AgentObjective, GatedChange, Policy, RiskClass, RiskRules
from scf_contracts.audit import AuditEvent
from scf_contracts.run_context import PULL_REQUEST_KEY, REVIEWS_KEY
from scf_db.audit.writer import SqlAuditWriter
from scf_db.base import in_workspace
from scf_db.factory_pause import autonomy_disabled, pauses_in_force
from scf_db.models import (
    AgentRun,
    ExternalRun,
    IntegrationQueueEntry,
    RiskClassification,
    Task,
    WorkflowRun,
)
from scf_db.models.integration_queue import ACTIVE_STATES
from scf_db.risk_repository import RiskRepository
from scf_integrations.code_hosts.github import check_runs_verdict
from scf_integrations.errors import GitHubError, GitHubRefusedError
from scf_integrations.github import GitHubClient
from scf_risk import derive, evaluate, requirements_for
from scf_risk.signals import signals_from_changes
from scf_worker.celery_app import celery_app
from scf_worker.dispatch import split_repo_name, workspace_mirrors
from scf_worker.finalizer import mint_token, workspace_credentials
from scf_worker.review_rules import policy_at
from scf_workflow.temporal.engine import TemporalWorkflowEngine
from scf_workflow.temporal.payloads import ChangeIntegrated

logger = logging.getLogger(__name__)

PROCESS_TASK = "scf.integration.process_queue"
SWEEP_TASK = "scf.integration.sweep_queues"
#: How long an entry waiting on the host (a branch update, pending checks) waits.
RETRY_SECONDS = 60

#: Reading a change to check it: nothing is written.
CHECK_TOKEN_PERMISSIONS: dict[str, str] = {
    "contents": "read",
    "pull_requests": "read",
    "checks": "read",
}
#: Updating a branch and integrating it, and reading its checks.
INTEGRATION_TOKEN_PERMISSIONS: dict[str, str] = {
    "contents": "write",
    "pull_requests": "write",
    "checks": "read",
}

Step = Literal["idle", "next", "wait"]

SCF_QUEUE = "scf"
NATIVE_QUEUE = "native"
#: The reason prefix of an entry the host took out of its own queue.
REMOVED_BY_HOST = "removed_by_host"


class Host(Protocol):
    """The repository host calls integration makes (``GitHubClient``'s own methods)."""

    def get_pull_request(self, repo: str, number: int) -> dict[str, Any]: ...
    def check_runs_for_ref(self, repo: str, ref: str) -> list[dict[str, Any]]: ...
    def behind_by(self, repo: str, base: str, head: str) -> int: ...
    def update_pr_branch(self, repo: str, number: int, *, expected_head: str) -> None: ...
    def list_pr_files(self, repo: str, number: int) -> list[dict[str, Any]]: ...
    def merge_pr(self, repo: str, number: int, *, method: str, expected_head: str) -> str: ...
    def close(self) -> None: ...


class NativeHost(Host, Protocol):
    """A host with its own merge queue (``GitHubClient``'s own methods, #259)."""

    def native_queue_enabled(self, repo: str, branch: str) -> bool: ...
    def merge_queue_state(self, repo: str, number: int) -> dict[str, Any]: ...
    def enqueue_pr(self, pull_request_id: str, *, expected_head: str, repo: str) -> None: ...
    def dequeue_pr(self, pull_request_id: str, *, repo: str) -> None: ...


#: ``(workspace, repository, permissions)`` -> a host client for that repository alone.
HostFactory = Callable[[uuid.UUID, str, dict[str, str]], Host]
#: ``(workspace, repository)`` -> the repository policy's ``risk_rules``.
RulesLoader = Callable[[uuid.UUID, str, str], RiskRules | None]
#: ``(session, workspace, run, change)``: tells a governed run its change is integrated.
RunTeller = Callable[[Session, uuid.UUID, uuid.UUID, ChangeIntegrated], object]


def github_host(
    workspace_id: uuid.UUID,
    repo: str,
    permissions: dict[str, str],
    *,
    session_factory: sessionmaker[Session],
) -> GitHubClient:
    """A client with a token for ``repo`` alone, from the workspace's credentials."""
    creds = workspace_credentials(workspace_id, repo, session_factory=session_factory)
    if creds is None:
        raise RuntimeError("this workspace has no GitHub App credentials")
    token = mint_token(
        creds, repo, permissions, workspace_id=workspace_id, session_factory=session_factory
    )
    return GitHubClient(token=token, base_url=creds.api_base_url)


def repository_policy(workspace_id: uuid.UUID, repo: str, branch: str) -> Policy | None:
    """The policy on ``branch`` of the workspace's mirror; ``None`` when unreadable."""
    try:
        owner, name = split_repo_name(repo)
        return policy_at(workspace_mirrors(workspace_id) / owner / name, branch)
    except Exception:  # no mirror, no policy, an invalid one: the secure default applies
        logger.warning("no readable policy for %s in workspace %s", repo, workspace_id)
        return None


def repository_rules(workspace_id: uuid.UUID, repo: str, branch: str) -> RiskRules | None:
    policy = repository_policy(workspace_id, repo, branch)
    return policy.risk_rules if policy is not None else None


# --------------------------------------------------------------------------- #
# Eligibility                                                                  #
# --------------------------------------------------------------------------- #


def within_threshold(risk_class: RiskClass, rules: RiskRules) -> bool:
    """At or below the automatic threshold; ``high`` and ``critical`` never are."""
    return RiskClass(risk_class) <= min(rules.automatic_threshold, RiskClass.LOW)


def eligibility_gaps(
    *,
    rules: RiskRules | None,
    classification: RiskClassification | None,
    checks_green: bool,
    review_passed: bool,
    attested: bool,
) -> list[str]:
    """The preconditions an automatic integration lacks; empty when it is eligible."""
    missing = []
    if rules is None or rules.enforcement != "enforcing":
        missing.append("risk_rules_enforcing")
    if classification is None:
        missing.append("classification_for_head")
    elif classification.fallback_applied:
        missing.append("classification_without_fallback")
    elif rules is not None and not within_threshold(classification.final_class, rules):
        missing.append("risk_class_within_threshold")
    if not checks_green:
        missing.append("required_checks_green")
    if not review_passed:
        missing.append("independent_review_passing")
    if not attested:
        missing.append("attestation_for_head")
    return missing


def externally_executed(
    session: Session, workspace_id: uuid.UUID, run: WorkflowRun | None, head: str
) -> bool:
    """Whether an external runner made the change, by ``run`` or by ``head`` (#263)."""
    made = AgentRun.output["artifacts"]["head_commit"].as_string() == head
    if run is not None:
        made = made | (AgentRun.workflow_run_id == run.id)
    return bool(
        session.scalar(
            select(
                select(ExternalRun.id)
                .join(AgentRun, AgentRun.id == ExternalRun.agent_run_id)
                .where(ExternalRun.workspace_id == workspace_id, made)
                .exists()
            )
        )
    )


def change_gaps(
    session: Session,
    workspace_id: uuid.UUID,
    run: WorkflowRun | None,
    *,
    repo: str,
    head: str,
    rules: RiskRules | None,
    checks_green: bool,
) -> tuple[RiskClassification | None, list[str]]:
    """The classification of ``head``, and what an automatic integration of it lacks.

    ``run`` is the governed run that built, reviewed and attested it, if one did. A
    change riskier than that run's estimate from before the build waits for a person (#615),
    and so does every change an external runner made (#263).
    """
    context = run.context if run is not None else {}
    reviews = [r for r in context.get(REVIEWS_KEY) or [] if r.get("verdict")]
    latest = max(reviews, key=lambda r: r.get("attempt", 0)) if reviews else {}
    classification = RiskRepository(session).latest_for(
        GatedChange(workspace_id=workspace_id, commit_sha=head)
    )
    attested = run is not None and (
        attestation_for(session, workspace_id, run.id, repository=repo, head_commit=head)
        is not None
    )
    missing = eligibility_gaps(
        rules=rules,
        classification=classification,
        checks_green=checks_green,
        review_passed=latest.get("verdict") == "approve",
        attested=attested,
    )
    estimate = pre_build_estimate(session, workspace_id, run.id) if run is not None else None
    if (
        classification is not None
        and estimate is not None
        and RiskClass(classification.final_class) > estimate
    ):
        missing.append("risk_class_within_estimate")
    if externally_executed(session, workspace_id, run, head):
        missing.append("not_externally_executed")
    return classification, missing


# --------------------------------------------------------------------------- #
# The queue interface and SCF's own queue                                    #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class QueuedChange:
    """An eligible change handed to its repository's queue."""

    workspace_id: uuid.UUID
    repository: str
    target_branch: str
    pr_number: int
    head_sha: str
    method: str
    risk_class: str
    classification_id: uuid.UUID
    authorisation_id: uuid.UUID | None
    workflow_run_id: uuid.UUID | None


class IntegrationQueue(Protocol):
    """Where an eligible change waits to be integrated into its target branch."""

    def enqueue(self, change: QueuedChange) -> str | None:
        """The commit when the host already integrated it; else ``None``: it waits."""
        ...


Kick = Callable[..., None]


def _kick(
    workspace_id: uuid.UUID, repository: str, target_branch: str, *, countdown: int = 0
) -> None:  # pragma: no cover - prod seam (broker)
    celery_app.send_task(
        PROCESS_TASK, args=[str(workspace_id), repository, target_branch], countdown=countdown
    )


class ScfIntegrationQueue:
    """SCF's own queue: a table keyed by repository and target branch."""

    implementation = SCF_QUEUE

    def __init__(self, session_factory: sessionmaker[Session], *, kick: Kick = _kick) -> None:
        self._sf = session_factory
        self._kick = kick

    def enqueue(self, change: QueuedChange) -> str | None:
        with self._sf() as session:
            entry = self._find(session, change)
            if entry is None:
                try:
                    session.add(_entry(change, self.implementation))
                    session.commit()
                except IntegrityError:  # a redelivered trigger queued it first
                    session.rollback()
                entry = self._find(session, change)
            assert entry is not None
            if entry.state == "integrated":
                return entry.commit_sha
            if entry.state == "left":  # handed in again at the same head: back of the queue
                entry.state, entry.reason, entry.head_sha = "queued", None, change.head_sha
                entry.queue = self.implementation
                entry.created_at = datetime.now(UTC)
                session.commit()
        self._kick(change.workspace_id, change.repository, change.target_branch)
        return None

    @staticmethod
    def _find(session: Session, change: QueuedChange) -> IntegrationQueueEntry | None:
        e = IntegrationQueueEntry
        return session.scalar(
            select(e).where(
                e.workspace_id == change.workspace_id,
                e.repository == change.repository,
                e.pr_number == change.pr_number,
                e.queued_head == change.head_sha,
            )
        )


class NativeIntegrationQueue(ScfIntegrationQueue):
    """The host's own queue: entries are handed to it and followed by the queue step.

    SCF neither updates the branch nor integrates it; the host re-runs its required
    checks on its own combined commit and integrates in its own order.
    """

    implementation = NATIVE_QUEUE

    def enqueue(self, change: QueuedChange) -> str | None:
        with self._sf() as session:
            entry = self._find(session, change)
            if entry is not None and (entry.reason or "").startswith(REMOVED_BY_HOST):
                raise RuntimeError(
                    f"the host removed pull request #{change.pr_number} at this head from its "
                    f"queue ({entry.reason})"
                )
        return super().enqueue(change)


def _entry(change: QueuedChange, queue: str = SCF_QUEUE) -> IntegrationQueueEntry:
    return IntegrationQueueEntry(
        workspace_id=change.workspace_id,
        repository=change.repository,
        target_branch=change.target_branch,
        pr_number=change.pr_number,
        queued_head=change.head_sha,
        head_sha=change.head_sha,
        merge_method=change.method,
        risk_class=change.risk_class,
        classification_id=change.classification_id,
        authorisation_id=change.authorisation_id,
        workflow_run_id=change.workflow_run_id,
        queue=queue,
        state="queued",
        # Arrival order, to the microsecond (a server default can tie within a second).
        created_at=datetime.now(UTC),
    )


def select_queue(
    workspace_id: uuid.UUID,
    repository: str,
    target_branch: str,
    *,
    host: HostFactory,
    session_factory: sessionmaker[Session],
) -> IntegrationQueue:
    """The host's queue when ``target_branch``'s rules require it, else SCF's own (#259).

    The host is asked each time; a host client with no way to tell has no native
    queue. A host that cannot answer fails closed: neither queue is chosen.
    """
    client = host(workspace_id, repository, CHECK_TOKEN_PERMISSIONS)
    try:
        asks = getattr(client, "native_queue_enabled", None)
        native = asks is not None and asks(repository, target_branch)
    except GitHubError as exc:
        raise RuntimeError(
            f"cannot tell whether {repository} {target_branch} uses the host's merge queue: {exc}"
        ) from exc
    finally:
        client.close()
    return (NativeIntegrationQueue if native else ScfIntegrationQueue)(session_factory)


@dataclass(frozen=True)
class _QueuePerBranch:
    """Defers :func:`select_queue` until the change names its target branch."""

    host: HostFactory
    session_factory: sessionmaker[Session]

    def enqueue(self, change: QueuedChange) -> str | None:
        queue = select_queue(
            change.workspace_id,
            change.repository,
            change.target_branch,
            host=self.host,
            session_factory=self.session_factory,
        )
        return queue.enqueue(change)


def queue_for(
    repository: str, *, session_factory: sessionmaker[Session], host: HostFactory
) -> IntegrationQueue:
    """The queue a repository's changes go through, chosen per target branch."""
    return _QueuePerBranch(host, session_factory)


# --------------------------------------------------------------------------- #
# The AUTO_MERGE port                                                          #
# --------------------------------------------------------------------------- #


class AutoIntegrationDispatcher:
    """Resolves a board task to its change, checks it, and hands it to its queue."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        policy: Policy | None,
        host: HostFactory,
        queues: Callable[[str], IntegrationQueue],
    ) -> None:
        self._sf = session_factory
        self._rules = policy.risk_rules if policy is not None else None
        self._host = host
        self._queues = queues

    def check(self, *, ref: str, ctx: ActionContext) -> MergeCheck:
        workspace_id = ctx.envelope.workspace_id
        with self._sf() as session:
            task = in_workspace(session, Task, uuid.UUID(ref), workspace_id)
            if task is None:
                raise LookupError(f"no task {ref} in this workspace")
            if len(task.repo_targets or []) > 1:
                raise LookupError(f"task {ref} spans several repositories: a person merges them")
            target = AgentObjective(
                objective="auto integration", repo_targets=task.repo_targets
            ).primary_repo_target
            # The pull requests the task's agent runs opened, by number, with the
            # governed run that reviewed and attested it (a direct agent run has none).
            opened: dict[int, WorkflowRun | None] = {}
            for agent_run in session.scalars(
                select(AgentRun).where(
                    AgentRun.workspace_id == workspace_id, AgentRun.task_id == task.id
                )
            ):
                artifacts = (agent_run.output or {}).get("artifacts") or {}
                if number := (artifacts.get("pull_request") or {}).get("number"):
                    opened[int(number)] = None
            for governed in session.scalars(
                select(WorkflowRun).where(
                    WorkflowRun.workspace_id == workspace_id, WorkflowRun.task_id == task.id
                )
            ):
                if number := (governed.context.get(PULL_REQUEST_KEY) or {}).get("number"):
                    opened[int(number)] = governed
        if target is None:
            raise LookupError(f"task {ref} names no repository")
        repo = target.repo
        host = self._host(workspace_id, repo, CHECK_TOKEN_PERMISSIONS)
        try:
            open_prs = {
                number: (run, pr)
                for number, run in opened.items()
                if (pr := host.get_pull_request(repo, number)).get("state") == "open"
                and not pr.get("merged")
            }
            if len(open_prs) != 1:
                raise LookupError(
                    f"task {ref} has {len(open_prs)} open pull requests from its agent runs; "
                    "automatic integration needs exactly one"
                )
            [(number, (run, pr))] = open_prs.items()
            head = str(pr["head"]["sha"])
            green, _, _ = check_runs_verdict(host.check_runs_for_ref(repo, head))
        finally:
            host.close()
        with self._sf() as session:
            classification, missing = change_gaps(
                session,
                workspace_id,
                run,
                repo=repo,
                head=head,
                rules=self._rules,
                checks_green=green,
            )
            authorisation = standing_authorisation(session, workspace_id, repo)
        change = {
            "repository": repo,
            "pull_request": number,
            "target_branch": str(pr["base"]["ref"]),
            "head": head,
            "workflow_run_id": str(run.id) if run is not None else None,
            "classification_id": str(classification.id) if classification else None,
            "risk_class": classification.final_class.value if classification else None,
        }
        return MergeCheck(missing=tuple(missing), authorisation_id=authorisation, change=change)

    def merge(self, *, check: MergeCheck, method: str, ctx: ActionContext) -> str | None:
        change = check.change
        return self._queues(change["repository"]).enqueue(
            QueuedChange(
                workspace_id=ctx.envelope.workspace_id,
                repository=change["repository"],
                target_branch=change["target_branch"],
                pr_number=int(change["pull_request"]),
                head_sha=change["head"],
                method=method,
                risk_class=change["risk_class"],
                classification_id=uuid.UUID(change["classification_id"]),
                authorisation_id=check.authorisation_id,
                workflow_run_id=uuid.UUID(change["workflow_run_id"])
                if change["workflow_run_id"]
                else None,
            )
        )


# --------------------------------------------------------------------------- #
# The queue step                                                               #
# --------------------------------------------------------------------------- #


def process_queue_step(
    session_factory: sessionmaker[Session],
    workspace_id: uuid.UUID,
    repository: str,
    target_branch: str,
    *,
    host: HostFactory,
    rules: RulesLoader,
    tell_run: RunTeller | None = None,
) -> Step:
    """Advance the oldest active entry of one repository and target branch by one step.

    ``next`` when the entry left the queue (the next one may go now), ``wait`` when it
    waits on the host, ``idle`` when the key has no active entry. Re-running it after a
    restart integrates nothing twice: an entry the host already integrated is done.

    While the factory is paused nothing is integrated (#610): entries wait, or leave when
    the pause cancels work in flight. ``SCF_AUTONOMY_DISABLED`` takes out every entry no
    person approved.

    The governed run of an integrated entry hears it through ``tell_run`` before the
    entry is committed, so a run that could not be told is told by a later step (#614).
    """
    e = IntegrationQueueEntry
    with session_factory() as session:
        # The lock serialises the key: a second worker waits here for the same entries.
        entries = session.scalars(
            select(e)
            .where(
                e.workspace_id == workspace_id,
                e.repository == repository,
                e.target_branch == target_branch,
                e.state.in_(ACTIVE_STATES),
            )
            .order_by(e.created_at, e.id)
            .with_for_update()
        ).all()
        if not entries:
            return "idle"
        client = host(workspace_id, repository, INTEGRATION_TOKEN_PERMISSIONS)
        try:
            pauses = pauses_in_force(session, workspace_id, [repository])
            policy_only = [x for x in entries if x.authorisation_id is not None]
            if pauses:
                leave = FACTORY_PAUSED if any(p.cancel_in_flight for p in pauses) else None
                step: Step = _hold(session, entries, client, leave)
            elif autonomy_disabled() and policy_only:
                step = _hold(session, policy_only, client, "autonomy_disabled")
            elif entries[0].queue == NATIVE_QUEUE:
                # The host integrates in its own order: every native entry is followed.
                native = cast(NativeHost, client)
                steps = [
                    _advance_native(session, entry, native, rules)
                    for entry in entries
                    if entry.queue == NATIVE_QUEUE
                ]
                step = "wait" if "wait" in steps else "next"
            else:
                step = _advance(session, entries[0], client, rules)
            for entry in entries:
                if tell_run and entry.state == "integrated" and entry.workflow_run_id:
                    change = _integration(entry, client)
                    tell_run(session, workspace_id, entry.workflow_run_id, change)
        finally:
            client.close()
        session.commit()
        return step


def _hold(
    session: Session, entries: Sequence[IntegrationQueueEntry], host: Host, leave: str | None
) -> Step:
    """Integrate none of ``entries``: they wait, or leave the queue with reason ``leave``.

    One in the host's own queue is taken out of it first, since the host would go on
    integrating it; one it integrated already is done.
    """
    for entry in entries:
        if entry.queue == NATIVE_QUEUE:
            native = cast(NativeHost, host)
            pr = native.merge_queue_state(entry.repository, entry.pr_number)
            if pr["state"] == "integrated":
                _done(session, entry, "integrated", "integrated", pr["commit"])
                continue
            if pr["state"] == "queued":
                native.dequeue_pr(pr["id"], repo=entry.repository)
                _audit(session, entry, "auto_integration.dequeued", leave or FACTORY_PAUSED)
            entry.state = "queued"
        if leave is not None:
            _done(session, entry, "left", leave)
    return "next" if all(entry.state not in ACTIVE_STATES for entry in entries) else "wait"


def _integration(entry: IntegrationQueueEntry, host: Host) -> ChangeIntegrated:
    """How ``entry`` was integrated; the host says who, when this queue did not (#614)."""
    if entry.reason == "integrated":
        details = {"pull_request": entry.pr_number, "commit": entry.commit_sha}
        return ChangeIntegrated("integrated_by_policy", details=details)
    return integration_on_host(
        host.get_pull_request(entry.repository, entry.pr_number), queued=True
    )


def tell_run_integrated(
    session: Session, workspace_id: uuid.UUID, run_id: uuid.UUID, change: ChangeIntegrated
) -> bool:
    """Tell a run's workflow; only a run on the durable engine waits for anything."""
    engine = select_workflow_engine(session=session, workspace_id=workspace_id)
    return isinstance(engine, TemporalWorkflowEngine) and engine.change_integrated(run_id, change)


def _advance(
    session: Session, entry: IntegrationQueueEntry, host: Host, rules: RulesLoader
) -> Step:
    repo, number = entry.repository, entry.pr_number
    pr = host.get_pull_request(repo, number)
    if pr.get("merged"):  # by a person, or by this queue before a restart
        return _done(session, entry, "integrated", "integrated_on_host", pr.get("merge_commit_sha"))
    if pr.get("state") != "open":
        return _done(session, entry, "left", "pull_request_closed")
    head = str(pr["head"]["sha"])
    if entry.state == "updating" and head == entry.head_sha:
        return "wait"  # the host has not updated the branch yet
    if head != entry.head_sha:
        changed = _reclassify(session, entry, host, head, rules)
        if changed:
            return _done(session, entry, "left", changed)
        entry.head_sha, entry.state = head, "queued"
    if host.behind_by(repo, entry.target_branch, head) > 0:
        try:
            host.update_pr_branch(repo, number, expected_head=head)
        except GitHubRefusedError:
            return _done(session, entry, "left", "branch_conflicts")
        entry.state = "updating"
        return "wait"
    green, why, _ = check_runs_verdict(host.check_runs_for_ref(repo, head))
    if not green:
        # shortcut: waits on pending or not yet created checks without a deadline; add one
        # if a repository's checks can fail to start on an updated branch.
        if why == "ci_no_check_runs" or why.startswith("ci_pending"):
            return "wait"
        return _done(session, entry, "left", "checks_failed")
    try:
        commit = host.merge_pr(repo, number, method=entry.merge_method, expected_head=head)
    except GitHubRefusedError as refused:
        if refused.status_code == 409:
            return "wait"  # the head moved after it was read: read it again
        return _done(session, entry, "left", "host_refused")
    return _done(session, entry, "integrated", "integrated", commit)


def _advance_native(
    session: Session, entry: IntegrationQueueEntry, host: NativeHost, rules: RulesLoader
) -> Step:
    """Hand an entry to the host's queue once, then follow it there until it leaves."""
    repo = entry.repository
    handed = entry.state == "in_host_queue"
    pr = host.merge_queue_state(repo, entry.pr_number)
    if pr["state"] == "integrated":  # by the host's queue, or by a person
        reason = "integrated" if handed else "integrated_on_host"
        return _done(session, entry, "integrated", reason, pr["commit"])
    if entry.authorisation_id is not None and (
        standing_authorisation(session, entry.workspace_id, repo) is None
    ):
        if pr["state"] == "queued":
            host.dequeue_pr(pr["id"], repo=repo)
        return _done(session, entry, "left", "authorisation_revoked")
    if pr["state"] == "queued":  # handed already, maybe before a restart: send nothing again
        entry.state = "in_host_queue"
        return "wait"
    if not pr["open"]:
        return _done(session, entry, "left", "pull_request_closed")
    if handed:
        why = pr["reason"] or "no reason given"
        return _done(session, entry, "left", f"{REMOVED_BY_HOST}: {why}"[:255])
    try:
        # Only at the head the change was found eligible at (or re-evaluated on, below).
        host.enqueue_pr(pr["id"], expected_head=entry.head_sha, repo=repo)
    except GitHubRefusedError as refused:
        refusal = f"host_refused: {refused}"[:255]
        _audit(session, entry, "auto_integration.refused", refusal)
        head = str(host.merge_queue_state(repo, entry.pr_number)["head"])
        if head == entry.head_sha:
            return _done(session, entry, "left", refusal)
        # The head moved: evaluated again on the new head, as SCF's own queue does.
        changed = _reclassify(session, entry, host, head, rules)
        if changed:
            return _done(session, entry, "left", changed)
        entry.head_sha, entry.reason = head, refusal
        return "wait"  # the next step hands it in at the new head
    entry.state, entry.reason = "in_host_queue", None
    return "wait"


def _reclassify(
    session: Session, entry: IntegrationQueueEntry, host: Host, head: str, rules: RulesLoader
) -> str | None:
    """Classify the updated head as #193 does; the reason to leave when its class changed."""
    found = rules(entry.workspace_id, entry.repository, entry.target_branch)
    if found is None or found.enforcement != "enforcing":
        return "risk_rules_not_enforcing"
    files = host.list_pr_files(entry.repository, entry.pr_number)
    signals = signals_from_changes(
        (str(f["filename"]), int(f.get("additions") or 0), int(f.get("deletions") or 0))
        for f in files
    )
    evaluation = evaluate(derive(signals, found), None)
    row = RiskRepository(session).record_classification(
        entry.workspace_id,
        evaluation,
        commit_sha=head,
        signals=signals.model_dump(mode="json", exclude={"paths"}),
        enforcement_mode=found.enforcement,
        pr_numbers=[entry.pr_number],
        workflow_run_id=entry.workflow_run_id,
        class_requirements={
            c.value: requirements_for(c, found).model_dump(mode="json") for c in RiskClass
        },
    )
    if evaluation.fallback_applied or evaluation.final_class.value != entry.risk_class:
        return "classification_changed"
    entry.classification_id = row.id
    return None


def _done(
    session: Session,
    entry: IntegrationQueueEntry,
    state: str,
    reason: str,
    commit: str | None = None,
) -> Step:
    entry.state, entry.reason, entry.commit_sha = state, reason, commit
    _audit(session, entry, f"auto_integration.{state}", reason, commit)
    return "next"


def _audit(
    session: Session,
    entry: IntegrationQueueEntry,
    action: str,
    reason: str,
    commit: str | None = None,
) -> None:
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=entry.workspace_id,
            action=action,
            actor_type="system",
            target_type="pull_request",
            target_id=entry.id,
            details={
                "repository": entry.repository,
                "pull_request": entry.pr_number,
                "target_branch": entry.target_branch,
                "head": entry.head_sha,
                "commit": commit,
                "reason": reason,
                # What the integration relied on (#195).
                "classification_id": str(entry.classification_id),
                "authorisation_id": str(entry.authorisation_id) if entry.authorisation_id else None,
                # Which queue integrated it (#259).
                "queue": entry.queue,
            },
        )
    )


# --------------------------------------------------------------------------- #
# Celery wiring                                                                #
# --------------------------------------------------------------------------- #


def _session_factory() -> sessionmaker[Session]:  # pragma: no cover - prod seam
    from scf_db import create_db_engine, create_session_factory, get_database_url

    return create_session_factory(create_db_engine(get_database_url()))


def process_queue_task(
    workspace_id: str, repository: str, target_branch: str
) -> str:  # pragma: no cover - prod seam
    """Advance one key's queue, then schedule its next step."""
    factory = _session_factory()
    ws = uuid.UUID(workspace_id)
    step = process_queue_step(
        factory,
        ws,
        repository,
        target_branch,
        host=partial(github_host, session_factory=factory),
        rules=repository_rules,
        tell_run=tell_run_integrated,
    )
    if step != "idle":
        _kick(ws, repository, target_branch, countdown=0 if step == "next" else RETRY_SECONDS)
    return step


def sweep_queues_task() -> int:  # pragma: no cover - prod seam
    """Resume every key with an active entry: a lost message never strands a queue."""
    e = IntegrationQueueEntry
    with _session_factory()() as session:
        keys = session.execute(
            select(e.workspace_id, e.repository, e.target_branch)
            .where(e.state.in_(ACTIVE_STATES))
            .distinct()
        ).all()
    for workspace_id, repository, target_branch in keys:
        _kick(workspace_id, repository, target_branch)
    return len(keys)


def register_integration_tasks() -> None:
    """Register the integration queue's Celery tasks (idempotent)."""
    celery_app.task(name=PROCESS_TASK)(process_queue_task)
    celery_app.task(name=SWEEP_TASK)(sweep_queues_task)


register_integration_tasks()


__all__ = [
    "CHECK_TOKEN_PERMISSIONS",
    "INTEGRATION_TOKEN_PERMISSIONS",
    "PROCESS_TASK",
    "SWEEP_TASK",
    "AutoIntegrationDispatcher",
    "Host",
    "IntegrationQueue",
    "NativeHost",
    "NativeIntegrationQueue",
    "QueuedChange",
    "ScfIntegrationQueue",
    "change_gaps",
    "eligibility_gaps",
    "github_host",
    "process_queue_step",
    "queue_for",
    "repository_policy",
    "repository_rules",
    "select_queue",
    "within_threshold",
]
