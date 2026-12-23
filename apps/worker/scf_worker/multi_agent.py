"""Supervised multi-agent dispatch (Task 17 — worker-side wiring of F27).

``scf.agent.run`` branches here when an :class:`~scf_contracts.AgentObjective`
selects ``execution_mode=supervised_multi_agent``: the run is driven by the
deterministic F27 :class:`~scf_coordinator.Supervisor` instead of a single
:class:`~scf_agent.AgentRunner`, returning the same ``AgentRunResult`` contract
(the Supervisor implements the foundation ``AgentRuntime`` protocol, so the task's
observable contract — a JSON-serialisable result dict, dedup marker, soft-time-limit
escalation — is unchanged).

Glue provided here, all injectable for tests:

* model clients — each subagent runtime is a real ``AgentRunner`` on the client
  resolved ONCE per run by :func:`scf_worker.agent_runner._resolve_model_client`
  (BYOK env lane, or the loud Task-1 scripted fallback);
* persistence — ``sub_agent_run`` rows land via the coordinator's own
  :class:`~scf_coordinator.SqlAlchemySubAgentRunSink` when the database and the
  objective's identity (``context.workspace_id`` + ``context.parent_agent_run_id``)
  are available. The supervisor's parent ``agent_run`` row (``is_supervisor=True``)
  is ensured before dispatch (it is the FK target of every ``sub_agent_run`` row)
  and finalized best-effort after the run. Without a reachable DB or identity the
  adapter degrades to the in-memory sink with a WARNING instead of failing the run
  (mirrors the fail-open recording sink in ``agent_runner``).

Recording limitation (Time-Travel Runs): ``SCF_RECORD_RUNS=1`` is a documented
no-op on this path. The single-agent recorder wraps exactly one runner's model and
tool boundaries into one linear ``RunCassette``; a supervised run spawns N subagent
runners (concurrently under fan-out) plus git worktree/merge side effects outside
the recorded boundaries, so a single shared cassette would interleave
nondeterministically and could not honestly replay. Rather than fake parity, the
branch logs a WARNING and records nothing; per-subagent cassettes need the durable
child ``agent_run`` linkage that is still parked (see
``agent_runner._maybe_persist_recording``).
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import sys
import uuid
from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from scf_agent import AgentRunner
from scf_agent.budget import BudgetedModelClient
from scf_agent.sandbox import (
    SandboxError,
    WorktreeSandbox,
    build_sandbox_provider,
    own_repository,
    resolve_sandbox_settings,
    worktree_git_dir,
)
from scf_agent.sandbox.settings import SandboxSettings, sandbox_toolchain
from scf_agent.tools import ToolRegistry, agent_tool_belt
from scf_contracts import (
    ROLE_TOOLS,
    AgentObjective,
    AgentRunResult,
    CommandOutput,
    ModelClient,
    RunStatus,
    SandboxSession,
    SubAgentRole,
)
from scf_contracts.run_context import MODEL_FALLBACK_KEY
from scf_coordinator import (
    CoordinatorDeps,
    CoordinatorSettings,
    InMemorySubAgentRunSink,
    SqlAlchemySubAgentRunSink,
    SubAgentRunSink,
    Supervisor,
)
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_db.session import create_session_factory
from scf_db.task_board import agent_run_ended, agent_run_started
from scf_obs.genai import INVOKE_WORKFLOW, agent_span
from scf_worker.dispatch import RepositoryUnavailable, resolve_run_repository
from scf_worker.model_fallback import fallback_record
from scf_worker.observability.cost import RunCostScope
from scf_worker.observability.genai import TracedToolRegistry
from scf_worker.review_rules import pin_policy_commit, policy_at, policy_ref
from scf_worker.run_workspace import _repo_policy

__all__ = ["run_supervised_objective"]

logger = logging.getLogger("scf.multi_agent")

#: A zero-arg callable yielding a (context-manager) SQLAlchemy session.
SessionFactory = Callable[[], Any]


def _as_uuid(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value)) if value else None
    except ValueError:
        return None


def with_parent_run_id(objective: AgentObjective) -> AgentObjective:
    """Pin ``context.parent_agent_run_id`` so persisted rows and the returned
    ``result.run_id`` share one identity (the Supervisor would otherwise mint an
    id internally that this adapter could not have created the parent row for)."""
    if _as_uuid(objective.context.get("parent_agent_run_id")) is not None:
        return objective
    parent_id = _as_uuid(objective.context.get("agent_run_id")) or uuid.uuid4()
    context = {**objective.context, "parent_agent_run_id": str(parent_id)}
    return objective.model_copy(update={"context": context})


def _ensure_parent_agent_run(
    session_factory: SessionFactory,
    *,
    parent_id: uuid.UUID,
    workspace_id: uuid.UUID,
    objective: AgentObjective,
) -> None:
    """The supervisor's own ``agent_run`` row, running: the one the API made, or a new one.

    Every ``sub_agent_run`` row FKs ``parent_agent_run_id -> agent_run.id``, so
    the parent row must exist before the graph dispatches (the coordinator's own
    Postgres suite seeds exactly this row). ``task_id`` is intentionally left
    NULL: the objective's task uuid is not guaranteed to exist in ``task``.
    """
    from scf_db.models import AgentRun

    with session_factory() as session:
        row = session.get(AgentRun, parent_id, with_for_update=True)
        if row is not None:
            if row.workspace_id == workspace_id and row.status is DbRunStatus.PENDING:
                row.status = DbRunStatus.RUNNING
                row.started_at = row.started_at or datetime.now(UTC)
                agent_run_started(session, row)
                session.commit()
            return
        session.add(
            AgentRun(
                id=parent_id,
                workspace_id=workspace_id,
                role="primary",
                is_supervisor=True,
                status=DbRunStatus.RUNNING,
                inputs={
                    "objective": objective.objective,
                    "execution_mode": objective.execution_mode.value,
                    "key": objective.key,
                },
                started_at=datetime.now(UTC),
            )
        )
        session.commit()


def _finalize_parent_agent_run(session_factory: SessionFactory, *, result: AgentRunResult) -> None:
    """Best-effort: mirror the final supervised status onto the parent row.

    Never raises — the run's contract is the returned ``AgentRunResult``; the
    row update is durable observability on top (same fail-open stance as the
    recording sink).
    """
    from scf_db.models import AgentRun

    if result.run_id is None:  # pragma: no cover - finalize always sets run_id
        return
    try:
        with session_factory() as session:
            row = session.get(AgentRun, result.run_id)
            if row is None:  # pragma: no cover - ensured before the run
                return
            row.status = DbRunStatus(result.status.value)
            agent_run_ended(session, row)
            row.pattern = result.artifacts.get("pattern")
            row.confidence = result.confidence
            row.output = {
                "summary": result.summary,
                "output": result.output,
                # Under artifacts, where GET /agent/runs/{id} reads it (#277).
                "artifacts": {
                    key: result.artifacts[key]
                    for key in ("governance", "checks_not_run")
                    if key in result.artifacts
                },
            }
            row.completed_at = datetime.now(UTC)
            session.commit()
    except Exception:
        logger.exception("failed to finalize supervisor agent_run row (non-fatal)")


def _resolve_sub_agent_sink(
    objective: AgentObjective,
) -> tuple[SubAgentRunSink, SessionFactory | None]:
    """The durable SQL sink when DB + identity allow it; else in-memory (loud)."""
    workspace_id = _as_uuid(objective.context.get("workspace_id"))
    parent_id = _as_uuid(objective.context.get("parent_agent_run_id"))
    if workspace_id is None or parent_id is None:
        logger.warning(
            "supervised run has no context.workspace_id/parent_agent_run_id; "
            "sub_agent_run rows will NOT be durable (in-memory sink)"
        )
        return InMemorySubAgentRunSink(), None
    try:
        session_factory = create_session_factory()
        _ensure_parent_agent_run(
            session_factory,
            parent_id=parent_id,
            workspace_id=workspace_id,
            objective=objective,
        )
        return SqlAlchemySubAgentRunSink(session_factory), session_factory
    except Exception:
        logger.warning(
            "database unavailable for supervised-run persistence; sub_agent_run "
            "rows will NOT be durable (in-memory sink)",
            exc_info=True,
        )
        return InMemorySubAgentRunSink(), None


@dataclass
class _SubAgentRuntime:
    model_client: ModelClient
    workspace_id: uuid.UUID
    #: The parent run's resolved mirror (dispatch.resolve_run_repository), never a
    #: caller-supplied path: ``repo_targets[].repo`` is a name, not a filesystem location.
    repo_root: Path | None = None
    #: The supervised run's context. A fan-out runs roles on pool threads, which start
    #: with an empty one, so each role runs in a copy to join the run's trace (#213).
    context: contextvars.Context = field(default_factory=contextvars.copy_context)
    #: The parent run's ledger keys: each role's model calls are the parent's spend (#472).
    cost_scope: RunCostScope | None = None
    #: The parent run's hard-cap check, asked before each role's model calls (#230, #472).
    spend_cap: Callable[[], str | None] | None = None

    def run(self, objective: AgentObjective) -> AgentRunResult:
        return self.context.copy().run(self._run, objective)

    def _run(self, objective: AgentObjective) -> AgentRunResult:
        role = SubAgentRole(objective.context["role"])
        allowed = ROLE_TOOLS[role].intersection(objective.allowed_actions)
        root = objective.context.get("worktree_path")
        target = objective.primary_repo_target
        run_id = uuid.uuid4()
        with (
            agent_span(role.value, run_id=run_id, workspace_id=self.workspace_id),
            ExitStack() as stack,
        ):
            # The coordinator only provisions worktrees for code-producing roles.
            git_dir: Path | None = None
            if root is None and self.repo_root is not None:
                sandbox = WorktreeSandbox(
                    self.repo_root, base_branch=target.base_branch if target else "main"
                )
                root = stack.enter_context(sandbox)
                git_dir = sandbox.git_dir
            if root is None:
                tools = _traced(ToolRegistry())
                result = AgentRunner(self._traced_model(), tools=tools).run(objective)
                result.run_id = run_id
                return result
            return self._run_in_worktree(objective, Path(root), allowed, run_id, git_dir)

    def _traced_model(self) -> ModelClient:
        # Local import, as in run_supervised_objective: agent_runner imports this module.
        from scf_worker.agent_runner import metered_model_client, traced_model_client

        metered = metered_model_client(self.model_client, self.cost_scope)
        if self.spend_cap is not None:
            # Only the cap: a role has no token budget of its own.
            metered = BudgetedModelClient(metered, max_tokens=sys.maxsize, spend_cap=self.spend_cap)
        return traced_model_client(metered, self.model_client)

    def _run_in_worktree(
        self,
        objective: AgentObjective,
        root: Path,
        allowed: frozenset[str],
        run_id: uuid.UUID,
        git_dir: Path | None = None,
    ) -> AgentRunResult:
        from scf_worker.agent_runner import assisted_model

        # The run's policy, from the base branch, as a single-agent run reads it (#681).
        policy = (
            policy_at(self.repo_root, policy_ref(objective))
            if self.repo_root is not None
            else _repo_policy(root)
        )
        target = objective.primary_repo_target
        if git_dir is None and self.repo_root is not None:  # the coordinator's own worktree
            git_dir = worktree_git_dir(self.repo_root, root)
        settings = SandboxSettings.from_env()
        spec = resolve_sandbox_settings(
            settings,
            policy.sandbox if policy else None,
            language=sandbox_toolchain(policy.languages if policy else []),
            agent_run_id=run_id,
            workspace_id=self.workspace_id,
            host_worktree_path=str(root),
        )
        provider = build_sandbox_provider(settings.model_copy(update={"kind": spec.kind}))
        if git_dir is not None:
            own_repository(root, git_dir, target.base_branch if target else "main")
        with asyncio.Runner() as loop:
            loop.run(provider.preflight())
            session = cast(SandboxSession, loop.run(provider.create(spec)))
            try:

                def run_command(command: str) -> CommandOutput:
                    return loop.run(
                        session.run(
                            command,
                            cwd=session.workspace_dir,
                            timeout_s=spec.exec_timeout_seconds,
                        )
                    )

                belt = agent_tool_belt(
                    root,
                    run_id=str(run_id),
                    model=lambda: assisted_model(self.model_client, objective.model),
                    commands=policy.commands if policy else None,
                    tests_command=policy.tests_command if policy else None,
                    run_command=run_command,
                    git_dir=git_dir,
                    identity=policy.commit_identity if policy else None,
                )
                tools = ToolRegistry()
                for name in belt.names():
                    tool = belt.get(name)
                    if tool is not None and tool.policy_action in allowed:
                        tools.register(tool)
                result = AgentRunner(
                    self._traced_model(), tools=_traced(tools), repo_root=root, use_worktree=False
                ).run(objective)
                result.run_id = run_id
                return result
            finally:
                with suppress(SandboxError):
                    loop.run(session.teardown(reason="run_complete"))


def _agent_factory(
    default_client: ModelClient,
    *,
    workspace_id: uuid.UUID | None = None,
    repo_root: Path | None = None,
    cost_scope: RunCostScope | None = None,
    spend_cap: Callable[[], str | None] | None = None,
) -> Callable[[ModelClient | None], _SubAgentRuntime]:
    """Build one subagent runtime per dispatch, on the per-role client when the
    coordinator routed one, else the run's shared default client."""

    context = contextvars.copy_context()

    def factory(model_client: ModelClient | None = None) -> _SubAgentRuntime:
        return _SubAgentRuntime(
            model_client or default_client,
            workspace_id or uuid.UUID(int=0),
            repo_root,
            context,
            cost_scope,
            spend_cap,
        )

    return factory


def _traced(tools: ToolRegistry) -> ToolRegistry:
    return cast(ToolRegistry, TracedToolRegistry(tools))


def run_supervised_objective(
    payload: dict[str, Any] | AgentObjective,
    *,
    model_client: ModelClient | None = None,
    sub_agent_sink: SubAgentRunSink | None = None,
    settings: CoordinatorSettings | None = None,
    resolve_repository: Callable[[AgentObjective], AgentObjective] | None = None,
    cost_scope: RunCostScope | None = None,
    spend_cap: Callable[[], str | None] | None = None,
) -> AgentRunResult:
    """Run a supervised multi-agent objective through the F27 Supervisor.

    Keyword seams exist for tests/DI only; the Celery task calls this with just
    the payload, and a run process (``scf_worker.run_main``) passes a
    ``resolve_repository`` that holds no source-control credentials, and a ``cost_scope``
    and ``spend_cap`` over its run record. Without them, a run whose parent row is in the
    database records each role's model calls through the process meter, keyed to the
    parent, and checks the hard caps over the parent's scope before each one (#230, #472).
    Settings come from the ``MULTI_AGENT_*`` environment — with ``MULTI_AGENT_ENABLED`` unset the
    coordinator's own gate escalates the run with
    ``needs_human_reason=multi_agent_disabled`` (never a silent single-agent
    fallback).
    """
    # Local import: agent_runner lazily imports this module inside the task body,
    # and this module needs its Task-1 model-client seam — resolve at call time.
    from scf_worker.agent_runner import (
        CHECKS_NOT_RUN,
        _recording_enabled,
        _resolve_model_client,
        _run_cost_scope,
        spend_cap_guard,
    )

    objective = (
        payload if isinstance(payload, AgentObjective) else AgentObjective.model_validate(payload)
    )
    objective = with_parent_run_id(objective)
    try:
        objective = pin_policy_commit((resolve_repository or resolve_run_repository)(objective))
    except RepositoryUnavailable as exc:
        return AgentRunResult(
            run_id=_as_uuid(objective.context.get("parent_agent_run_id")),
            task_id=objective.task_id,
            status=RunStatus.FAILED,
            error=str(exc),
            artifacts={"governance": "none"},
        )
    repo_path = objective.context.get("repo_path")

    if _recording_enabled():
        logger.warning(
            "SCF_RECORD_RUNS=1 is not supported on the supervised multi-agent "
            "path; this run will NOT be recorded (single-cassette record/replay "
            "cannot honestly capture N concurrent subagent runners — see the "
            "scf_worker.multi_agent module docstring)"
        )

    session_factory: SessionFactory | None = None
    if sub_agent_sink is None:
        sub_agent_sink, session_factory = _resolve_sub_agent_sink(objective)

    client = _resolve_model_client(model_client)
    workspace_id = _as_uuid(objective.context.get("workspace_id")) or uuid.UUID(int=0)
    parent_id = _as_uuid(objective.context.get("parent_agent_run_id"))
    if cost_scope is None and session_factory is not None and parent_id is not None:
        cost_scope = _run_cost_scope(objective, parent_id, workspace_id, session_factory)
        if spend_cap is None:
            from scf_api.services.observability_analytics_service import build_analytics_service

            spend_cap = spend_cap_guard(
                build_analytics_service(cast(Any, session_factory)),
                workspace_id=workspace_id,
                project_id=cost_scope.project_id,
                repository=objective.context.get("repo_full_name"),
                task_id=objective.task_id,
            )
    # The Supervisor is a deterministic graph: an ``invoke_workflow`` span over the roles.
    with agent_span(
        run_id=parent_id,
        workspace_id=workspace_id,
        operation=INVOKE_WORKFLOW,
    ):
        deps = CoordinatorDeps(
            agent_factory=_agent_factory(
                client,
                workspace_id=workspace_id,
                repo_root=Path(repo_path) if repo_path else None,
                cost_scope=cost_scope,
                spend_cap=spend_cap,
            ),
            sub_agent_sink=sub_agent_sink,
            settings=settings or CoordinatorSettings.from_env(),
        )
        result = Supervisor(deps).run(objective)
        fell_back = fallback_record(client)
        if fell_back is not None:
            result.artifacts[MODEL_FALLBACK_KEY] = fell_back
    # Supervised runs have no workflow run (ADR-0007): they passed no gate (#277).
    result.artifacts["governance"] = "none"
    if result.status == RunStatus.SUCCEEDED and objective.primary_repo_target is not None:
        result.artifacts["checks_not_run"] = CHECKS_NOT_RUN  # no path here runs them (#928)
    if session_factory is not None:
        _finalize_parent_agent_run(session_factory, result=result)
    return result
