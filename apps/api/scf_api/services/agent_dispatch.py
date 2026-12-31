"""Shared agent-run admission + tracker objective building (spec M M3).

One code path creates and enqueues an agent run, whether the caller is a
person hitting ``POST /agent/runs`` or the worker reacting to a tracker label
webhook (``scf_worker.tasks.pm_dispatch``):

* :func:`create_and_enqueue_run` — strip every server-owned context key, set
  identity server-side, refuse unconnected repositories, persist the
  ``AgentRun`` row *before* enqueueing, and mark it failed when the broker
  refuses. (Factored out of ``scf_api.routers.agent``.)
* :func:`build_tracker_objective` — build the objective from a *re-fetched*
  tracker item (never from a webhook payload): title, body truncated to
  20,000 characters, acceptance criteria parsed from a
  ``## Acceptance criteria`` section. Tracker text is untrusted (ADR-0014):
  it is labelled with its source in the run context and can never set a
  server-owned context key — the builder writes no tracker-derived context
  at all; provenance is returned separately as forge-set server context.
* :func:`route_task_run` — give a native task run with no repository the one its
  project's board routes choose (#374).
* :func:`resolve_tracker_ref` — resolve ``provider:key`` (e.g.
  ``github_issues:acme/widgets#42``) through the PM link store / connection,
  workspace-scoped; anything unknown or foreign is simply not found.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.observability.audit import AuditCategory, AuditLog
from scf_api.services.board_routes import MULTI_REPOSITORY_ROUTE, routed_targets, routes_of
from scf_api.services.factory_pause import FactoryPaused, refuse_paused
from scf_api.services.observability_analytics_service import (
    ObservabilityAnalyticsService,
    build_analytics_service,
)
from scf_api.settings import get_settings
from scf_board.exceptions import NoProjectError
from scf_board.sql_service import SqlAlchemyBoardService
from scf_contracts import (
    AcceptanceCriterion,
    AgentObjective,
    AgentRunResult,
    ExecutionMode,
    RepoTarget,
    TaskDTO,
)
from scf_contracts.pm import ExternalTask, RoutingFacts
from scf_db.default_branch import stored_target, with_default_branch
from scf_db.factory_pause import target_repos
from scf_db.models import AgentRun, ExternalRun, RepositoryConnection, Task, TaskDependency
from scf_db.models.enums import PMProvider as DbPMProvider
from scf_db.models.enums import RepoProvider
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_db.models.enums import TaskStatus as DbTaskStatus
from scf_db.models.pm import PMConnection, PMTaskLink
from scf_integrations.code_hosts import RepositoryOnOtherServer, RepositoryOnTwoHosts
from scf_integrations.code_hosts.github import git_base_url
from scf_integrations.github import GitHubClient

logger = logging.getLogger("scf_api.services.agent_dispatch")

#: Run-context keys only the server sets; any caller-supplied value is dropped.
SERVER_OWNED_CONTEXT = frozenset(
    {
        "agent_run_id",
        "workspace_id",
        "parent_agent_run_id",
        "repo_path",
        "repo_full_name",
        "worktree_path",
        "role",
        "workflow_run_id",
        "failing_checks",
        "held_out_failed",
        # Questions the clarifier answered (#625).
        "clarifications",
        # Set on a run no person started (#626).
        "automatic",
        "intake",
        # A revision's pull request branch and the review it answers (#387).
        "revision_branch",
        "requested_changes",
        # A line's agent station: its tools and token cap (#327).
        "station",
        # The plan a person approved for the run (#821).
        "approved_plan",
        # Each repository of a run over several, and the branch a revision continues (#381).
        "repositories",
        "revision_branches",
    }
)

#: Tracker provenance keys (spec M): likewise forge-set only, so neither an API
#: caller nor tracker text can forge a tracker identity, actor, or source.
TRACKER_CONTEXT_KEYS = frozenset(
    {"tracker", "source", "actor", "tracker_ref", "pm_connection_id", "sender_login"}
)

#: Every context key a caller may not set: SCF sets these itself.
STRIPPED_CONTEXT = SERVER_OWNED_CONTEXT | TRACKER_CONTEXT_KEYS
_STRIPPED_CONTEXT = STRIPPED_CONTEXT

#: Tracker issue bodies are untrusted and unbounded; the objective carries at
#: most this many characters of one.
MAX_TRACKER_BODY_CHARS = 20_000


class RepoNotConnected(ValueError):
    """The objective names a repository not connected to the workspace."""


class AgentEnqueueFailed(RuntimeError):
    """The persisted run could not be enqueued (row already marked failed)."""


class TrackerRefNotFound(LookupError):
    """A ``provider:key`` tracker ref is unknown in the caller's workspace."""


class TaskNotFound(LookupError):
    """The objective's board task is unknown in the caller's workspace."""


class GovernedRunRefused(ValueError):
    """A governed run cannot start; ``reason`` names why (#276)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class UngovernedRunRefused(GovernedRunRefused):
    """A repository-changing run would run outside a workflow run, outside development."""

    def __init__(self, why: str) -> None:
        super().__init__(f"ungoverned_run_refused: {why}")


class ExternalRunRefused(GovernedRunRefused):
    """The run asks for an external runner and cannot have one (#208)."""


class TaskBlocked(GovernedRunRefused):
    """The task depends on tasks that are not done yet (#646)."""

    def __init__(self, keys: list[str]) -> None:
        super().__init__(f"task_blocked_by: {', '.join(keys)}")


def refuse_blocked_task(session: Session, task: Task) -> None:
    """Raise ``TaskBlocked`` while any task ``task`` depends on is not done (#646)."""
    blockers = session.scalars(
        select(Task.key)
        .join(TaskDependency, TaskDependency.depends_on_id == Task.id)
        .where(TaskDependency.task_id == task.id, Task.status != DbTaskStatus.DONE)
        .order_by(Task.key)
    ).all()
    if blockers:
        raise TaskBlocked(list(blockers))


class SpendCapRefused(RuntimeError):
    """A hard spend cap covering the run is spent or cannot be evaluated (#230)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class DurableEngineUnavailable(RuntimeError):
    """The durable engine is selected but could not start the run: never a fallback."""


def ungoverned_runs_allowed() -> bool:
    """Only development may run a repository-changing run with no workflow run (#277).

    Owner decision 2026-11-15 (spec FR-005): when the durable engine is unavailable,
    production refuses the run; development runs it, labelled ungoverned.
    """
    return get_settings().environment == "development"


def refuse_ungoverned(objective: AgentObjective) -> None:
    """Raise ``UngovernedRunRefused`` for a repository-changing run outside development."""
    if objective.primary_repo_target is None or ungoverned_runs_allowed():
        return
    if objective.run_kind == "report":  # it changes no repository (#649)
        return
    if objective.execution_mode == ExecutionMode.SUPERVISED_MULTI_AGENT:
        raise UngovernedRunRefused("supervised runs are not governed")
    raise UngovernedRunRefused("the durable engine is not selected")


def repo_connected(session: Session, workspace_id: uuid.UUID, repo: str) -> bool:
    """An active repository connection in this workspace names ``repo``."""
    row = session.scalar(
        select(RepositoryConnection.id).where(
            RepositoryConnection.workspace_id == workspace_id,
            RepositoryConnection.is_active.is_(True),
            (RepositoryConnection.repo_id == repo) | (RepositoryConnection.name == repo),
        )
    )
    return row is not None


def repository_hosts(
    session: Session, workspace_id: uuid.UUID, repos: Iterable[str | None]
) -> dict[str | None, str]:
    """The server each of ``repos`` is connected on; one connected on two servers is left out."""
    rows = session.execute(
        select(RepositoryConnection.name, RepositoryConnection.host).where(
            RepositoryConnection.workspace_id == workspace_id,
            RepositoryConnection.is_active.is_(True),
            RepositoryConnection.name.in_({repo for repo in repos if repo}),
        )
    ).all()
    found: dict[str, set[str]] = {}
    for name, host in rows:
        found.setdefault(name, set()).add(host)
    return {name: hosts.pop() for name, hosts in found.items() if len(hosts) == 1}


def refuse_other_github_server(session: Session, workspace_id: uuid.UUID, repo: str) -> None:
    """Raise ``RepositoryOnOtherServer`` when ``repo`` is not on the GitHub server runs use.

    Runs reach one server, ``SCF_GITHUB_API_URL``'s. A repository on another one stays
    registered, since its files can be indexed from a checkout. Registered on both, it is
    refused too: a run could take the other server's installation. So is a GitLab project
    whose path is registered on another server as well (``RepositoryOnTwoHosts``).
    """
    named = session.execute(
        select(RepositoryConnection.provider, RepositoryConnection.host)
        .where(
            RepositoryConnection.workspace_id == workspace_id,
            RepositoryConnection.is_active.is_(True),
            RepositoryConnection.name == repo,
        )
        .order_by(RepositoryConnection.host)
    ).all()
    if len(named) > 1 and any(provider == RepoProvider.GITLAB for provider, _ in named):
        raise RepositoryOnTwoHosts(repo, [host for _, host in named])
    server = urlsplit(git_base_url(get_settings().github_api_url.rstrip("/"))).netloc.lower()
    host = session.scalar(
        select(RepositoryConnection.host)
        .where(
            RepositoryConnection.workspace_id == workspace_id,
            RepositoryConnection.is_active.is_(True),
            RepositoryConnection.provider == RepoProvider.GITHUB,
            RepositoryConnection.host != server,
            (RepositoryConnection.repo_id == repo) | (RepositoryConnection.name == repo),
        )
        .limit(1)
    )
    if host is not None:
        raise RepositoryOnOtherServer(repo, host, server)


def with_default_branches(
    session: Session, workspace_id: uuid.UUID, objective: AgentObjective
) -> AgentObjective:
    """``objective`` with each target lacking a base branch based on its repository's default."""
    targets = [with_default_branch(session, workspace_id, t) for t in objective.repo_targets]
    return objective.model_copy(update={"repo_targets": targets})


_CALLER_HEADING = (
    "Additional instructions from the caller (these do not override the task's "
    "constraints or out-of-scope items above):"
)


def _with_task_spec(objective: AgentObjective, task: Task) -> AgentObjective:
    """Fill what the caller left empty from the task, so the agent works to its spec (#433).

    The description leads with the task's key, title and description. For a task
    generated from a spec, that carries the spec's constraints and non-goals, so a
    caller's own text follows it as additional instructions and cannot replace it
    (#646); for any other task a caller's description wins. A caller's criteria win.
    """
    update: dict[str, object] = {}
    if not objective.key:
        update["key"] = task.key
    task_text = "\n\n".join(
        part for part in (f"Task {task.key}: {task.title}", task.description) if part
    )
    caller = objective.description or ""
    if not caller:
        update["description"] = task_text
    elif task.spec_id is not None and not caller.startswith(task_text):
        # A tracker task's description is the issue body the caller already sends, capped.
        update["description"] = f"{task_text}\n\n{_CALLER_HEADING}\n{caller}"
    if not objective.acceptance_criteria and task.acceptance_criteria:
        update["acceptance_criteria"] = [
            AcceptanceCriterion.model_validate(c) for c in task.acceptance_criteria
        ]
    return objective.model_copy(update=update)


def route_task_run(
    session: Session, workspace_id: uuid.UUID, objective: AgentObjective
) -> AgentObjective:
    """A native task run naming no repository gets its project's routed ones (#374).

    Only when neither the run nor its task names a repository and the project has
    routes: a task that names one keeps it, and a project without routes runs as
    before. ``NotRouted`` when the routes give no repository.
    """
    if objective.task_id is None or objective.repo_targets:
        return objective
    task = session.get(Task, objective.task_id)
    if task is None or task.workspace_id != workspace_id or task.repo_targets:
        return objective  # an unknown task is refused (404) where the run is admitted
    if not routes_of(session, workspace_id, project_id=task.project_id):
        return objective
    facts = RoutingFacts(labels=[str(label) for label in task.labels or []])
    targets = routed_targets(session, workspace_id, facts, project_id=task.project_id)
    return objective.model_copy(update={"repo_targets": targets})


def session_analytics(session: Session) -> ObservabilityAnalyticsService:
    """The analytics service reading through ``session`` itself, so it never closes it."""
    return build_analytics_service(cast(Any, lambda: nullcontext(session)))


def refuse_spent_caps(
    caps: ObservabilityAnalyticsService,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID | None,
    repository: str | None = None,
    task_id: uuid.UUID | None = None,
    audit: AuditLog | None = None,
) -> None:
    """Raise ``SpendCapRefused`` when a hard cap covering the run is spent (#230).

    The refusal is audited with the cap's identity, its spend and its limit.
    """
    refusal = caps.hard_cap_refusal(
        workspace_id=workspace_id, project_id=project_id, repository=repository, task_id=task_id
    )
    if refusal is None:
        return
    budget, spent = refusal.budget, refusal.status
    if audit is None:
        from scf_api.observability.audit_db import default_audit_log

        audit = default_audit_log()
    audit.record(
        category=AuditCategory.SYSTEM,
        action="agent_run_refused",
        workspace_id=workspace_id,
        target=str(budget.id) if budget else None,
        status="spend_cap",
        detail=refusal.reason,
        metadata={
            "budget_id": str(budget.id) if budget else None,
            "budget_name": budget.name if budget else None,
            "spend": str(spent.spend_in_budget_currency) if spent else None,
            "spend_usd": str(spent.spend_usd) if spent else None,
            "limit": str(budget.amount) if budget else None,
            "currency": budget.currency if budget else None,
        },
    )
    raise SpendCapRefused(refusal.reason)


def create_and_enqueue_run(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    objective: AgentObjective,
    enqueue: Callable[[AgentObjective], None],
    server_context: dict | None = None,
    caps: ObservabilityAnalyticsService | None = None,
    audit: AuditLog | None = None,
    park_for: uuid.UUID | None = None,
) -> AgentRunResult:
    """Persist an ``AgentRun`` for ``objective`` and enqueue it.

    With ``park_for``, the person who starts it, the run is parked for an external runner
    instead (#208): SCF's worker never executes it, and ``enqueue`` only has it resolve the
    commit a repository run starts from (#261). A setting only the worker would apply is
    then refused (``ExternalRunRefused``) rather than accepted and dropped.

    Trust boundary: paths, identities, roles and tracker provenance in the run
    context are the server's to set. A caller-supplied ``repo_path`` or
    ``worktree_path`` would let a run act on another tenant's mirror or
    anywhere on the worker host; a forged ``tracker`` block would let tracker
    text drive write-back to an issue it does not own. ``server_context`` is
    forge-set provenance applied after stripping.

    This is the direct path: outside development a repository-changing run is
    refused here (``UngovernedRunRefused``), before anything is persisted (#277).
    So is a run under a spent hard spend cap (``SpendCapRefused``, #230); ``caps``
    defaults to reading budgets and the ledger through ``session``. So is a run while the
    factory is paused for it (``FactoryPaused``, #610).
    """
    refuse_ungoverned(objective)
    if len(objective.repo_targets) > 1 and objective.execution_mode == ExecutionMode.SINGLE_AGENT:
        # This path works in one repository and opens one pull request (#381).
        raise GovernedRunRefused(
            f"{MULTI_REPOSITORY_ROUTE}: only a run of the durable engine takes several repositories"
        )
    if park_for is not None and (unsupported := _unsupported_settings(objective, None)):
        raise ExternalRunRefused(f"external_run_unsupported: {', '.join(unsupported)}")
    project_id = None
    if objective.task_id is not None:
        task = session.get(Task, objective.task_id)
        if task is None or task.workspace_id != workspace_id:
            raise TaskNotFound(str(objective.task_id))
        refuse_blocked_task(session, task)
        objective = _with_task_spec(objective, task)
        project_id = task.project_id
    refuse_paused(session, workspace_id, [t.repo for t in objective.repo_targets])
    refuse_spent_caps(
        caps or session_analytics(session),
        workspace_id=workspace_id,
        project_id=project_id,
        repository=target.repo if (target := objective.primary_repo_target) else None,
        task_id=objective.task_id,
        audit=audit,
    )
    run_id = uuid.uuid4()
    context = {k: v for k, v in objective.context.items() if k not in _STRIPPED_CONTEXT}
    context |= {"agent_run_id": str(run_id), "workspace_id": str(workspace_id)}
    if server_context:
        context |= server_context
    for target in objective.repo_targets:
        if not repo_connected(session, workspace_id, target.repo):
            raise RepoNotConnected(target.repo)
        refuse_other_github_server(session, workspace_id, target.repo)
    objective = with_default_branches(session, workspace_id, objective)
    if objective.primary_repo_target is not None:
        context["repo_full_name"] = objective.primary_repo_target.repo
    if objective.execution_mode == ExecutionMode.SUPERVISED_MULTI_AGENT:
        context["parent_agent_run_id"] = str(run_id)
    objective = objective.model_copy(update={"context": context})
    row = AgentRun(
        id=run_id,
        workspace_id=workspace_id,
        task_id=objective.task_id,
        inputs=objective.model_dump(mode="json"),
        skill_profile=objective.skill_profile.name if objective.skill_profile else None,
        is_supervisor=objective.execution_mode == ExecutionMode.SUPERVISED_MULTI_AGENT,
        status=DbRunStatus.PENDING,
    )
    session.add(row)
    if park_for is not None:
        session.flush()
        session.add(
            ExternalRun(
                workspace_id=workspace_id,
                agent_run_id=run_id,
                started_by=park_for,
                repo=context.get("repo_full_name"),
            )
        )
    # A fast worker must see the row before it consumes the message.
    session.commit()
    if park_for is not None and objective.primary_repo_target is None:
        return AgentRunResult(run_id=run_id, task_id=objective.task_id)
    try:
        enqueue(objective)
    except Exception as exc:
        row.status = DbRunStatus.FAILED
        row.output = {"error": "enqueue_failed"}
        session.commit()
        logger.exception("failed to enqueue agent run %s", run_id)
        raise AgentEnqueueFailed(str(run_id)) from exc
    return AgentRunResult(run_id=run_id, task_id=objective.task_id)


def claim_task_repository(task: Task, objective: AgentObjective) -> bool:
    """Make ``task`` name the objective's repositories; ``False`` when it names others.

    Every step of a governed run (the guard, the agent, the checks, the pull
    requests) reads the task's repositories, and a task with none gets the objective's.
    The caller commits.
    """
    target = objective.primary_repo_target
    if target is None:
        return True
    current = AgentObjective(objective="claim", repo_targets=task.repo_targets)
    if current.primary_repo_target is None:
        task.repo_targets = [stored_target(t) for t in objective.repo_targets]
        return True
    named = {t.repo.lower() for t in current.repo_targets}
    return (
        current.primary_repo_target.repo.lower() == target.repo.lower()
        and {t.repo.lower() for t in objective.repo_targets} == named
    )


def _delivery_differs(task: Task, objective: AgentObjective) -> bool:
    """Whether the objective asks for another ``delivery`` than its task, whose one counts."""
    stored = {t.repo.lower(): t.delivery for t in map(RepoTarget.model_validate, task.repo_targets)}
    return any(
        "delivery" in asked.model_fields_set
        and stored.get(asked.repo.lower(), asked.delivery) != asked.delivery
        for asked in objective.repo_targets
    )


#: What a governed run's agent step takes from the kept objective; the task sets the
#: rest (its model, actions and execution mode). See ``agent_run_service`` (#276).
_GOVERNED_FIELDS = frozenset(
    {"task_id", "key", "objective", "description", "acceptance_criteria", "repo_targets", "context"}
)


#: Where a setting goes instead, when that is not the task's field of its name.
_SETTING_GOES = {
    "instructions": "put it in the task's description",
    "repo_targets": "set the skill profile on the task",
    "execution_mode": "set single_agent on the task",
} | dict.fromkeys(("model", "run_kind", "confidence_threshold", "max_retries"), "leave it out")


def _unsupported_settings(objective: AgentObjective, task: Task | None) -> list[str]:
    """The settings a governed run's agent would not apply, so must not be accepted."""
    unsupported = set(objective.model_dump(exclude_defaults=True)) - _GOVERNED_FIELDS
    if any(target.skill_profile for target in objective.repo_targets):
        unsupported.add("repo_targets")  # every repository takes the task's skill profile
    if task is not None and task.execution_mode == ExecutionMode.SUPERVISED_MULTI_AGENT:
        unsupported.add("execution_mode")  # the agent step refuses it (ADR-0007)
    return [
        f"{name} ({_SETTING_GOES.get(name, 'set it on the task')})" for name in sorted(unsupported)
    ]


#: The key of a workflow run's trigger that says who executes its agent steps (#264).
EXECUTION_TARGET_KEY = "execution_target"
EXTERNAL_RUNNER = "external_runner"


_TITLE_CHARS = 512  # as wide as the column


def runner_ignores(task: Task) -> list[str]:
    """The task's settings an external runner would ignore."""
    ignored = [name for name in ("allowed_actions", "restricted_actions") if getattr(task, name)]
    # A lease names one repository, and its bundle holds one (#264, #381).
    return ignored + ["repo_targets"] * (len(target_repos(task.repo_targets)) > 1)


def start_governed_run(
    session: Session,
    *,
    workspace_id: uuid.UUID,
    objective: AgentObjective,
    started_by: str,
    server_context: dict | None = None,
    external_runner: bool = False,
    create_task: bool = False,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Start the workflow run a repository-changing objective runs inside (#276).

    The agent runs in the workflow, after its gates, on the objective's text kept
    on the run (as issue dispatch keeps it, #171) and the task's settings. A
    request that sets anything else is refused rather than accepted and dropped, with
    every problem it has in the one refusal (#724).
    Returns the workflow run's id and the id its first agent step will take.
    Server-owned and tracker context keys are stripped: ``server_context`` is
    SCF's own provenance for a tracker reference or an A2A message. With ``external_runner``
    each agent step is parked for a runner instead of running on SCF's worker (#264); every
    gate stays. With ``create_task`` an objective that names no task gets a new one, which a
    refusal does not keep.
    """
    from scf_api.services.workflow_engine import select_workflow_engine
    from scf_workflow.exceptions import DuplicateRunError, WorkflowError
    from scf_workflow.multi_repo import MergePlanBuilder
    from scf_workflow.temporal.engine import TemporalWorkflowEngine
    from scf_workflow.temporal.ids import agent_run_id

    problems: list[str] = []
    task = None
    if objective.task_id is None and create_task:
        board = SqlAlchemyBoardService(sessionmaker(session.get_bind()), workspace_id)
        try:
            task = board.add_task(
                session,
                TaskDTO(
                    title=objective.objective[:_TITLE_CHARS],
                    description=objective.description,
                    acceptance_criteria=objective.acceptance_criteria,
                ),
            )
        except NoProjectError as exc:
            raise GovernedRunRefused(str(exc)) from exc
        objective = objective.model_copy(update={"task_id": task.id})
    elif objective.task_id is None:
        problems.append(
            "governed_run_requires_task: create one with POST /board/tasks and send its id "
            "as task_id"
        )
    else:
        task = session.get(Task, objective.task_id)
        if task is None or task.workspace_id != workspace_id:
            raise TaskNotFound(str(objective.task_id))
        try:
            refuse_blocked_task(session, task)
        except TaskBlocked as exc:
            problems.append(exc.reason)
    unsupported = _unsupported_settings(objective, task)
    if unsupported:
        problems.append(f"governed_run_unsupported: {', '.join(unsupported)}")
    unconnected = [
        target.repo
        for target in objective.repo_targets
        if not repo_connected(session, workspace_id, target.repo)
    ]
    if unconnected and not problems:
        raise RepoNotConnected(unconnected[0])
    problems += [f"repository {repo!r} is not connected to this workspace" for repo in unconnected]
    for repo in [t.repo for t in objective.repo_targets]:
        try:
            refuse_other_github_server(session, workspace_id, repo)
        except RepositoryOnOtherServer as exc:
            problems.append(str(exc))
    objective = with_default_branches(session, workspace_id, objective)
    # A refusal commits nothing, so the claim is not kept.
    if task is not None and not claim_task_repository(task, objective):
        problems.append("task_repository_mismatch")
    elif task is not None and _delivery_differs(task, objective):
        problems.append("task_delivery_mismatch: set delivery on the task's repository target")
    if external_runner and task is not None and (ignored := runner_ignores(task)):
        problems.append(f"external_run_unsupported: {', '.join(ignored)} (change it on the task)")
    if task is not None and task.repo_targets:
        try:  # what the run does with several repositories, before anything is cloned (#381)
            MergePlanBuilder.build([RepoTarget.model_validate(t) for t in task.repo_targets])
        except WorkflowError as exc:
            problems.append(f"repo_targets: {exc}")
    if problems or task is None:
        raise GovernedRunRefused("; ".join(problems))
    repositories: list[str | None] = [*target_repos(task.repo_targets)]
    for repository in repositories or [None]:
        refuse_spent_caps(  # as the direct path does, before any gate runs (#898)
            session_analytics(session),
            workspace_id=workspace_id,
            project_id=task.project_id,
            repository=repository,
            task_id=task.id,
        )
    refuse_paused(session, workspace_id, target_repos(task.repo_targets))
    objective = _with_task_spec(objective, task)
    own = {k: v for k, v in objective.context.items() if k not in STRIPPED_CONTEXT}
    trigger: dict[str, object] = {
        "source": "api",
        "started_by": started_by,
        "objective": objective.model_copy(update={"context": own}).model_dump(mode="json"),
    }
    if server_context:
        # The agent renders the tracker item's text as untrusted data under this label.
        trigger["source_label"] = server_context.get("source")
        trigger["tracker"] = server_context.get("tracker")
        if "a2a" in server_context:  # what the A2A message named (#211)
            trigger["a2a"] = server_context["a2a"]
    if external_runner:
        trigger[EXECUTION_TARGET_KEY] = EXTERNAL_RUNNER
    engine = select_workflow_engine(session=session, workspace_id=workspace_id)
    assert isinstance(engine, TemporalWorkflowEngine)  # the caller selected the durable engine
    try:
        run = engine.start(task.id, trigger=trigger, started_by=started_by)
    except DuplicateRunError as exc:
        raise GovernedRunRefused("governed_run_active") from exc
    except Exception as exc:  # refuse, never fall back: an unreachable server leaves no row
        logger.exception("the durable engine could not start a run for task %s", task.id)
        raise DurableEngineUnavailable(str(task.id)) from exc
    session.commit()
    assert run.id is not None  # the engine assigns it on start
    return run.id, agent_run_id(run.id)


# --------------------------------------------------------------------------- #
# Tracker objective building                                                  #
# --------------------------------------------------------------------------- #

_AC_HEADING = re.compile(r"^##\s+Acceptance criteria\s*$", re.IGNORECASE)
_NEXT_HEADING = re.compile(r"^##\s+")
_AC_ITEM = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(?:\[[ xX]\]\s+)?(.+?)\s*$")


def parse_acceptance_criteria(body: str) -> list[AcceptanceCriterion]:
    """Bullet/numbered items under a ``## Acceptance criteria`` heading."""
    criteria: list[AcceptanceCriterion] = []
    in_section = False
    for line in body.splitlines():
        if _AC_HEADING.match(line):
            in_section = True
            continue
        if in_section and _NEXT_HEADING.match(line):
            break
        if not in_section:
            continue
        match = _AC_ITEM.match(line)
        if match and match.group(1):
            criteria.append(AcceptanceCriterion(id=f"AC-{len(criteria) + 1}", text=match.group(1)))
    return criteria


def build_tracker_objective(
    external: ExternalTask,
    *,
    connection_id: uuid.UUID,
    repo_targets: list[RepoTarget],
    actor: str,
    sender_login: str | None = None,
    delivery_id: str | None = None,
    payload_hash: str | None = None,
    task_id: uuid.UUID | None = None,
) -> tuple[AgentObjective, dict]:
    """Objective + forge-set server context for one re-fetched tracker item.

    The objective's own ``context`` is empty: provenance (``source`` label per
    ADR-0014, ``actor``, and the ``tracker`` block the write-back keys on) is
    returned separately so :func:`create_and_enqueue_run` applies it after
    stripping — tracker text has no path into it.
    """
    body = (external.description_md or "")[:MAX_TRACKER_BODY_CHARS]
    provider = external.provider.value
    ref = f"{provider}:{external.external_key}"
    objective = AgentObjective(
        task_id=task_id,
        key=external.external_key,
        objective=external.title,
        description=body,
        repo_targets=repo_targets,
        acceptance_criteria=parse_acceptance_criteria(body),
    )
    server_context = {
        "source": ref,
        "actor": actor,
        "tracker": {
            "ref": ref,
            "provider": provider,
            "external_id": external.external_id,
            "external_key": external.external_key,
            "connection_id": str(connection_id),
            "sender_login": sender_login,
            "actor": actor,
            "delivery_id": delivery_id,
            # The signed body's hash: the dispatch guard dedupes on it too,
            # so a re-driven delivery with an identical body cannot dispatch.
            "payload_hash": payload_hash,
        },
    }
    return objective, server_context


# --------------------------------------------------------------------------- #
# Tracker reference resolution                                                #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ResolvedTrackerRef:
    connection: PMConnection
    external_id: str
    #: The linked board task, when resolution went through the link store.
    task_id: uuid.UUID | None = None


_GITHUB_KEY = re.compile(r"^(?P<repo>[^#]+)#(?P<number>[1-9][0-9]*)$")


def resolve_tracker_ref(
    session: Session, workspace_id: uuid.UUID, tracker_ref: str
) -> ResolvedTrackerRef:
    """Resolve ``provider:key`` in ``workspace_id`` or raise ``TrackerRefNotFound``.

    Resolution order: the durable PM link store (``pm_task_link.external_key``),
    then — for GitHub Issues, whose keys embed the repository — the workspace
    connection for that repository. A foreign workspace's link or connection
    is indistinguishable from an unknown one.
    """
    provider_name, sep, key = tracker_ref.partition(":")
    if not sep or not provider_name or not key:
        raise TrackerRefNotFound(tracker_ref)
    try:
        provider = DbPMProvider(provider_name)
    except ValueError:
        raise TrackerRefNotFound(tracker_ref) from None

    link = session.scalar(
        select(PMTaskLink).where(
            PMTaskLink.workspace_id == workspace_id,
            PMTaskLink.provider == provider,
            PMTaskLink.external_key == key,
        )
    )
    if link is not None:
        connection = session.get(PMConnection, link.connection_id)
        if connection is None or connection.workspace_id != workspace_id:
            raise TrackerRefNotFound(tracker_ref)
        return ResolvedTrackerRef(
            connection=connection, external_id=link.external_id, task_id=link.scf_task_id
        )

    if provider is DbPMProvider.GITHUB_ISSUES:
        match = _GITHUB_KEY.match(key)
        if match is not None:
            # The stored key may be URL-form; compare normalised owner/repo.
            candidates = (
                session.execute(
                    select(PMConnection).where(
                        PMConnection.workspace_id == workspace_id,
                        PMConnection.provider == provider,
                    )
                )
                .scalars()
                .all()
            )
            connection = next(
                (
                    candidate
                    for candidate in candidates
                    if GitHubClient.owner_repo(candidate.external_project_key).lower()
                    == match["repo"].lower()
                ),
                None,
            )
            if connection is not None:
                return ResolvedTrackerRef(connection=connection, external_id=match["number"])
    raise TrackerRefNotFound(tracker_ref)


__all__ = [
    "MAX_TRACKER_BODY_CHARS",
    "SERVER_OWNED_CONTEXT",
    "TRACKER_CONTEXT_KEYS",
    "AgentEnqueueFailed",
    "DurableEngineUnavailable",
    "FactoryPaused",
    "GovernedRunRefused",
    "RepoNotConnected",
    "ResolvedTrackerRef",
    "SpendCapRefused",
    "TaskBlocked",
    "TaskNotFound",
    "TrackerRefNotFound",
    "UngovernedRunRefused",
    "build_tracker_objective",
    "claim_task_repository",
    "create_and_enqueue_run",
    "parse_acceptance_criteria",
    "refuse_blocked_task",
    "refuse_other_github_server",
    "refuse_spent_caps",
    "refuse_ungoverned",
    "repo_connected",
    "resolve_tracker_ref",
    "route_task_run",
    "session_analytics",
    "start_governed_run",
    "ungoverned_runs_allowed",
    "with_default_branches",
]
