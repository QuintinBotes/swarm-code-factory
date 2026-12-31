"""Persist and enqueue agent objectives, read runs, and replay/fork recordings."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import logging
import os
import uuid
from collections.abc import Callable
from datetime import datetime
from functools import lru_cache
from typing import Annotated, Any, Literal

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_agent import AgentRunner
from scf_agent.providers import (
    ModelClientConfig,
    ModelClientError,
    ModelClientUnavailable,
    build_model_client,
)
from scf_agent.replay import RunCassette
from scf_agent.testing import ScriptedModelClient, finish_response
from scf_api.auth.rbac import Permission
from scf_api.db import get_db
from scf_api.deps import Principal, SettingsDep, get_current_principal
from scf_api.enqueue import WORKER_QUEUE, celery_app
from scf_api.observability.redaction import redact_text
from scf_api.routers._rbac import require_permission
from scf_api.routers.knowledge import _workspace_root
from scf_api.routers.policy import _refused, _repo_dir
from scf_api.schemas.fork import ForkRunRequest, ForkRunResponse
from scf_api.schemas.replay import (
    ReplayCallDiffOut,
    ReplayDivergenceOut,
    ReplayRunRequest,
    ReplayRunResponse,
)
from scf_api.services.agent_dispatch import (
    SERVER_OWNED_CONTEXT,  # noqa: F401  (re-export: historical import path)
    AgentEnqueueFailed,
    DurableEngineUnavailable,
    FactoryPaused,
    GovernedRunRefused,
    RepoNotConnected,
    SpendCapRefused,
    TaskNotFound,
    TrackerRefNotFound,
    build_tracker_objective,
    create_and_enqueue_run,
    repository_hosts,
    resolve_tracker_ref,
    route_task_run,
    start_governed_run,
)
from scf_api.services.board_routes import NotRouted, board_repositories, routed_targets
from scf_api.services.external_runs import runners_allowed
from scf_api.services.fork_service import (
    PromptOverrideModelClient,
    fork_recording,
)
from scf_api.services.pull_request_status import (
    ClientFactory,
    PullRequestStatus,
    PullRequestUnavailable,
    StatusCache,
    run_pull_request_status,
    workspace_github_client,
)
from scf_api.services.replay_service import replay_recording
from scf_api.services.run_hold import not_started
from scf_api.services.workflow_engine import resolve_backend
from scf_api.settings import Settings, get_settings
from scf_contracts import AgentObjective, AgentRunResult, ExecutionMode, ModelClient
from scf_db.base import in_workspace
from scf_db.models import AgentRun, RunRecording, WorkflowRun
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_integrations.code_hosts import RepositoryOnOtherServer
from scf_integrations.pm.errors import ExternalNotFound, ProviderError
from scf_policy import (
    SkillProfileNotAllowedError,
    enforce_skill_profile_allowed,
    load_policy,
)
from scf_policy.loader import PolicyFileRefused

logger = logging.getLogger("scf_api.routers.agent")

router = APIRouter(
    prefix="/agent",
    tags=["agent"],
    dependencies=[Depends(get_current_principal)],
)

# Authorization: starting a run requires RUN_AGENT (member / agent-runner /
# admin); a read-only viewer is denied. Reading a run requires READ.
RunnerPrincipalDep = Annotated[Principal, Depends(require_permission(Permission.RUN_AGENT))]
ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]
SessionDep = Annotated[Session, Depends(get_db)]


# --------------------------------------------------------------------------- #
# Durable run store                                                            #
# --------------------------------------------------------------------------- #


class AgentRunStore:
    """Database-backed runs; also serves the Slack status reader."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def put(self, result: AgentRunResult, *, workspace_id: uuid.UUID) -> AgentRunResult:
        if result.run_id is None:
            result.run_id = uuid.uuid4()
        self.session.add(
            AgentRun(
                id=result.run_id,
                workspace_id=workspace_id,
                status=DbRunStatus(result.status.value),
                steps=[step.model_dump(mode="json") for step in result.steps],
                output=result.model_dump(mode="json"),
                confidence=result.confidence,
            )
        )
        self.session.commit()
        return result

    def get(self, run_id: uuid.UUID, *, workspace_id: uuid.UUID) -> AgentRunResult | None:
        row = self.session.scalar(
            select(AgentRun).where(AgentRun.id == run_id, AgentRun.workspace_id == workspace_id)
        )
        if row is None:
            return None
        return AgentRunResult.model_validate(
            {
                **(row.output or {}),
                "run_id": row.id,
                "task_id": row.task_id
                or row.inputs.get("task_id")
                or (row.output or {}).get("task_id"),
                "status": row.status.value,
                "steps": row.steps,
                "confidence": row.confidence,
            }
        )

    def owner_of(self, run_id: uuid.UUID) -> uuid.UUID | None:
        """Return the workspace that owns ``run_id``, or ``None`` if unknown.

        Read-only: the Slack ``/forge status`` slash command
        is unauthenticated untrusted intake (it carries no SCF principal), so
        the handler resolves the owning workspace from the run id and then reads
        the run back through the normal workspace-scoped :meth:`get`. An unknown
        id yields ``None`` -> the handler returns its not-found copy.
        """
        return self.session.scalar(select(AgentRun.workspace_id).where(AgentRun.id == run_id))


# --------------------------------------------------------------------------- #
# Runner + store dependencies (overridable for tests / BYOK swap)             #
# --------------------------------------------------------------------------- #


#: Raised when a run is requested on a deployment that cannot call a model.
_NO_PROVIDER_DETAIL = (
    "no model provider is configured, so this run cannot be executed. Set "
    "SCF_MODEL_PROVIDER (anthropic|openai) and a key "
    "(SCF_MODEL_API_KEY, or the provider-native ANTHROPIC_API_KEY / "
    "OPENAI_API_KEY), or store one in the workspace vault. Note that the dev "
    "stack reads deploy/.env.dev, not the repo-root .env. To run offline with "
    "canned output instead, set SCF_ALLOW_SCRIPTED_AGENT=1 — never where a "
    "run's result is trusted."
)


def _scripted_fallback_runner() -> AgentRunner:
    """The offline deterministic runner, only when explicitly opted in.

    Carries no confidence: the previous default attached ``confidence=0.9`` to a
    canned string, asserting near-certainty about a result that involved no
    reasoning at all.
    """
    model = ScriptedModelClient(
        responses=[],
        default=finish_response(
            "Offline scripted agent (SCF_ALLOW_SCRIPTED_AGENT=1): no model was "
            "called and no work was performed.",
        ),
    )
    return AgentRunner(model)


def _default_runner() -> AgentRunner:
    """Build the runner, or refuse when this deployment cannot call a model.

    A run that cannot reach a model has not succeeded, and must not report that
    it has. The previous default silently substituted the scripted client, whose
    every objective "finishes cleanly" — so a run that did nothing was
    indistinguishable downstream from one that did the work.

    The offline client is still available, but only behind an explicit
    ``SCF_ALLOW_SCRIPTED_AGENT``, so it can never be reached by accident.
    """
    config = ModelClientConfig.from_env()
    if config is not None:
        try:
            return AgentRunner(build_model_client(config, redactor=redact_text))
        except ModelClientUnavailable as exc:
            # The lane IS configured and its SDK is missing — a deployment
            # error, not an invitation to fake the result.
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    f"model provider {config.provider!r} is configured but its SDK is "
                    f"not installed: {exc}"
                ),
            ) from exc
        except ModelClientError as exc:
            # Same class of deployment error, different cause: the provider is
            # configured but the client cannot be built from that config at all
            # — e.g. a local-CLI bridge URL with a blank
            # `SCF_CLI_BRIDGE_TOKEN`. Without this branch that misconfigured
            # env var surfaced as an unhandled 500 instead of the documented,
            # actionable 503 (final review, I1).
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    f"model provider {config.provider!r} is configured but a client "
                    f"could not be built from it: {exc}"
                ),
            ) from exc

    if get_settings().allow_scripted_agent:
        logger.warning(
            "SCF_ALLOW_SCRIPTED_AGENT is set and no model provider is configured: "
            "agent runs will return canned output and perform NO work. Never use "
            "this where a run's result is trusted."
        )
        return _scripted_fallback_runner()

    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_NO_PROVIDER_DETAIL)


@lru_cache(maxsize=1)
def _agent_runner_singleton() -> AgentRunner:
    return _default_runner()


def get_agent_runner() -> AgentRunner:
    """Return the process-wide agent runner (override in tests via DI)."""
    return _agent_runner_singleton()


def get_agent_store(session: SessionDep) -> AgentRunStore:
    """Return a request-scoped database store (override in tests via DI)."""
    return AgentRunStore(session)


_celery_app = celery_app  # the seam tests monkeypatch


def enqueue_agent_run(objective: AgentObjective) -> None:
    _celery_app().send_task(
        "scf.agent.run",
        args=[objective.model_dump(mode="json")],
        kwargs={"idempotency_key": objective.context["agent_run_id"]},
        queue=WORKER_QUEUE,
    )


def enqueue_external_prepare(objective: AgentObjective) -> None:
    """Have the worker resolve what a run parked for an external runner starts from (#261)."""
    _celery_app().send_task(
        "agent.prepare_external_run", args=[objective.context["agent_run_id"]], queue=WORKER_QUEUE
    )


def get_external_prepare() -> Callable[[AgentObjective], None]:
    return enqueue_external_prepare


def get_agent_enqueue() -> Callable[[AgentObjective], None]:
    return enqueue_agent_run


RunnerDep = Annotated[AgentRunner, Depends(get_agent_runner)]
StoreDep = Annotated[AgentRunStore, Depends(get_agent_store)]
EnqueueDep = Annotated[Callable[[AgentObjective], None], Depends(get_agent_enqueue)]
PrepareDep = Annotated[Callable[[AgentObjective], None], Depends(get_external_prepare)]


# --------------------------------------------------------------------------- #
# Per-role model client factory (Time-Travel Runs — counterfactual fork)       #
# --------------------------------------------------------------------------- #

#: Turn a concrete model string into a :class:`~scf_contracts.ModelClient` — the
#: same per-role seam the coordinator uses (``CoordinatorDeps.model_client_factory``)
#: so a fork can re-run against a *different* model.
ForkModelFactory = Callable[[str], ModelClient]


def _default_fork_model_factory(model: str) -> ModelClient:
    """Build a client bound to ``model`` from the BYOK env config, else offline.

    Reuses the HARD-02 ``ModelClientConfig`` -> ``build_model_client`` seam,
    swapping in the requested ``model``. When no provider is configured (or its
    SDK is absent) it degrades to the offline deterministic
    :class:`ScriptedModelClient` so the fork endpoint still returns a
    counterfactual result without any live provider call (hermetic tests / no
    BYOK creds).
    """
    config = ModelClientConfig.from_env()
    if config is not None:
        try:
            return build_model_client(
                dataclasses.replace(config, model=model), redactor=redact_text
            )
        except ModelClientError:
            # The parent class: the SDK extra may be missing
            # (`ModelClientUnavailable`) or the configured provider may be
            # unbuildable (e.g. a blank bridge token). A fork is a
            # counterfactual and stays available offline either way.
            pass
    # Same rule as a live run: never assert confidence in a canned answer. A
    # fork is a counterfactual, so it stays available offline — but it says so.
    return ScriptedModelClient(
        responses=[],
        default=finish_response(
            "Offline fork: no model was called, so this counterfactual reflects no "
            "reasoning about the alternative.",
        ),
    )


def get_fork_model_factory() -> ForkModelFactory:
    """Return the fork model-client factory (override in tests via DI)."""
    return _default_fork_model_factory


ForkModelFactoryDep = Annotated[ForkModelFactory, Depends(get_fork_model_factory)]


# --------------------------------------------------------------------------- #
# Routes                                                                      #
# --------------------------------------------------------------------------- #


def _requested_skill_profiles(objective: AgentObjective) -> list[str]:
    """The distinct skill-profile names this run requests (objective + targets)."""
    names: dict[str, None] = {}
    if objective.skill_profile is not None:
        names.setdefault(objective.skill_profile.name, None)
    for target in objective.repo_targets:
        if target.skill_profile:
            names.setdefault(target.skill_profile, None)
    return list(names)


def _enforce_skill_profiles(
    objective: AgentObjective, settings: Settings, principal: Principal
) -> None:
    """Hard-enforce ``policy.skill_profiles.allowed`` before a run is admitted.

    The policy is loaded from ``context['repo_root']`` when supplied, resolved
    inside the workspace's directory like the ``/policy`` routes (403 outside it or
    through a link, 422 not a directory); a run that requests a profile the repo
    policy does not allow is rejected with HTTP 422 (fail-closed governance). No
    policy file means no restriction to apply.
    """
    repo_root = objective.context.get("repo_root")
    if not isinstance(repo_root, str) or not repo_root:
        return
    # A checkout that does not exist yet has no policy to apply, as before; a file is refused.
    if not os.path.exists(_workspace_root(settings, principal.workspace_id, repo_root)):
        return
    try:
        policy = load_policy(_repo_dir(settings, principal, repo_root))
    except PolicyFileRefused as exc:
        raise _refused() from exc
    except (FileNotFoundError, ValueError, ValidationError, yaml.YAMLError):
        return
    names = _requested_skill_profiles(objective)
    requested: list[str | None] = list(names) if names else [None]
    for name in requested:
        try:
            enforce_skill_profile_allowed(policy, name)
        except SkillProfileNotAllowedError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from exc


class CreateRunRequest(AgentObjective):
    """``POST /agent/runs`` body: an objective, or a tracker reference.

    With ``tracker_ref`` (``provider:key``, e.g.
    ``github_issues:acme/widgets#42``) the objective is built from the
    re-fetched tracker item instead and the caller's ``objective`` text is not
    required (spec M M3). Two changes from the pre-M3 contract: without
    ``tracker_ref`` a blank ``objective`` is refused (422) instead of admitted,
    and caller-supplied context keys beyond the server-owned set — ``source``,
    ``actor``, ``tracker``, ``tracker_ref``, ``pm_connection_id`` and
    ``sender_login`` — are stripped before the run is persisted.
    """

    objective: str = ""
    tracker_ref: str | None = None
    #: Who executes the run: SCF's worker, or an external runner that leases it (#208).
    execution_target: Literal["worker", "external_runner"] = "worker"


class CreateRunResponse(AgentRunResult):
    """``POST /agent/runs`` result: the agent run, and the workflow run it runs in.

    Under the Temporal backend a repository-changing run is governed (#276):
    ``workflow_run_id`` names its workflow run, and ``run_id`` the agent run its
    first agent step will create, after the workflow's gates. Until then that
    agent run reads as not found. Otherwise ``workflow_run_id`` is null.
    """

    workflow_run_id: uuid.UUID | None = None


def get_tracker_adapter_factory() -> Callable[[Any], Any]:
    """Resolve a PM adapter for a connection (lazy; override in tests).

    Construction is deferred until a ``tracker_ref`` actually needs resolving,
    so the plain run path never builds the PM service (vault/session wiring).
    """

    def _factory(connection: Any) -> Any:
        from scf_api.routers.pm import get_pm_service

        return get_pm_service().adapter_for(connection)

    return _factory


TrackerAdapterFactoryDep = Annotated[Callable[[Any], Any], Depends(get_tracker_adapter_factory)]


def _objective_from_tracker_ref(
    principal: Principal,
    store: AgentRunStore,
    tracker_adapters: Callable[[Any], Any],
    body: CreateRunRequest,
) -> tuple[AgentObjective, dict]:
    assert body.tracker_ref is not None
    try:
        resolved = resolve_tracker_ref(store.session, principal.workspace_id, body.tracker_ref)
    except TrackerRefNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="tracker ref not found"
        ) from exc
    adapter = tracker_adapters(resolved.connection)
    try:
        external = asyncio.run(adapter.fetch_external(resolved.external_id))
    except ExternalNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="tracker ref not found"
        ) from exc
    except ProviderError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    # The board's routes choose the repository (#374); a caller may pick another of
    # the board's targets, never a repository outside them.
    board = resolved.connection.id
    if body.repo_targets:
        allowed = board_repositories(store.session, principal.workspace_id, pm_connection_id=board)
        outside = [t.repo for t in body.repo_targets if t.repo.lower() not in allowed]
        if outside:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"repository {outside[0]!r} is not a target of this board's routes",
            )
        targets = body.repo_targets
    else:
        try:
            targets = routed_targets(
                store.session, principal.workspace_id, external.routing, pm_connection_id=board
            )
        except NotRouted as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from None
    return build_tracker_objective(
        external,
        connection_id=resolved.connection.id,
        repo_targets=targets,
        actor=f"user:{principal.user_id}",
        task_id=resolved.task_id,
    )


def _check_local_root(settings: Settings, principal: Principal, root: str) -> None:
    """A report run's checkout must be a directory in the workspace's sync directory.

    403 outside it or with none configured, 422 when missing. The worker resolves it
    again before it reads, so a link swapped in later is refused there too.
    """
    try:
        if not os.path.isdir(_workspace_root(settings, principal.workspace_id, root)):
            raise ValueError("local_root is missing or not a directory")
    except ValueError as exc:  # also a NUL byte
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


@router.post("/runs", response_model=CreateRunResponse, status_code=status.HTTP_202_ACCEPTED)
def run(
    principal: RunnerPrincipalDep,
    runner: RunnerDep,
    store: StoreDep,
    enqueue: EnqueueDep,
    prepare: PrepareDep,
    tracker_adapters: TrackerAdapterFactoryDep,
    settings: SettingsDep,
    body: CreateRunRequest,
) -> AgentRunResult:
    """Admit a run only when a provider is available, then dispatch it.

    Under the Temporal backend a run that names a repository starts a workflow run
    and its agent runs behind the workflow's gates (#276). Such a run belongs to a board
    task: a person who names none gets a new one, named after the objective. Any other run is
    enqueued for the worker. A run under a spent hard spend cap is refused with
    402 and a detail naming the cap (#230).
    """
    server_context: dict | None = None
    external = body.execution_target == "external_runner"
    if external and not settings.runner_protocol_enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="external_runner_disabled")
    if external and not runners_allowed(
        store.session, principal.workspace_id, settings.environment
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, detail="external_runner_not_allowed")
    if external and body.tracker_ref:  # its write-back runs in the worker
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="a run for an external runner takes an objective, not a tracker_ref",
        )
    if body.tracker_ref and body.run_kind == "report":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="a report run takes an objective, not a tracker_ref",
        )
    if body.tracker_ref:
        objective, server_context = _objective_from_tracker_ref(
            principal, store, tracker_adapters, body
        )
    else:
        if not body.objective:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="objective is required when tracker_ref is not given",
            )
        # Unset fields stay unset, so admission can tell a base branch nobody named (#515).
        objective = AgentObjective.model_validate(
            body.model_dump(exclude={"tracker_ref", "execution_target"}, exclude_unset=True)
        )
        _enforce_skill_profiles(objective, settings, principal)
        if objective.local_root is not None:
            _check_local_root(settings, principal, objective.local_root)
        try:
            objective = route_task_run(store.session, principal.workspace_id, objective)
        except NotRouted as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from None
    governable = (
        objective.primary_repo_target is not None
        # A supervised run stays on its direct path (ADR-0007), governed nowhere (#277).
        and objective.execution_mode != ExecutionMode.SUPERVISED_MULTI_AGENT
        # A report run changes nothing, so no workflow gate applies to it (#649).
        and objective.run_kind != "report"
    )
    try:
        if governable and resolve_backend() == "temporal":
            workflow_run_id, agent_run_id = start_governed_run(
                store.session,
                workspace_id=principal.workspace_id,
                objective=objective,
                started_by=f"user:{principal.user_id}",
                server_context=server_context,
                external_runner=external,
                # For a person only: no agent and no key without an owner adds to the board.
                create_task=not body.tracker_ref
                and not principal.agent
                and principal.user_id != principal.credential_id,
            )
            started = in_workspace(
                store.session, WorkflowRun, workflow_run_id, principal.workspace_id
            )
            return CreateRunResponse(
                run_id=agent_run_id,
                task_id=started.task_id if started is not None else objective.task_id,
                workflow_run_id=workflow_run_id,
            )
        return create_and_enqueue_run(
            store.session,
            workspace_id=principal.workspace_id,
            objective=objective,
            enqueue=prepare if external else enqueue,
            server_context=server_context,
            park_for=principal.user_id if external else None,
        )
    except RepoNotConnected as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"repository {exc.args[0]!r} is not connected to this workspace",
        ) from exc
    except RepositoryOnOtherServer as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except AgentEnqueueFailed as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="agent run could not be enqueued",
        ) from exc
    except TaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="task not found") from exc
    except GovernedRunRefused as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.reason) from exc
    except FactoryPaused as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SpendCapRefused as exc:
        # 402, not 429 or 503: the refusal holds until the cap's period rolls over or
        # an owner raises it; retrying sooner cannot succeed.
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=exc.reason
        ) from exc
    except DurableEngineUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="durable_engine_unavailable"
        ) from exc


class AgentRunSummary(BaseModel):
    """One row of ``GET /agent/runs``."""

    id: uuid.UUID
    status: str
    #: ``provider:key`` of the tracker issue the run was started from, if any.
    tracker_ref: str | None = None
    #: The repository the run works on, and the server it is on, such as ``github.com``.
    repository: str | None = None
    host: str | None = None
    created_at: datetime
    finished_at: datetime | None = None


def _tracker_ref(inputs: dict | None) -> str | None:
    tracker = ((inputs or {}).get("context") or {}).get("tracker")
    ref = tracker.get("ref") if isinstance(tracker, dict) else None
    return ref if isinstance(ref, str) else None


def _repository(inputs: dict | None) -> str | None:
    """The run's first repository, as its objective names it."""
    targets = (inputs or {}).get("repo_targets") or []
    return targets[0].get("repo") if targets else None


class AgentRunView(AgentRunResult):
    """``GET /agent/runs/{id}``: the result, and the repository the run works on."""

    repository: str | None = None
    host: str | None = None


@router.get("/runs", response_model=list[AgentRunSummary])
def list_runs(
    session: SessionDep,
    principal: ReaderDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[AgentRunSummary]:
    """The caller's workspace runs, newest first (#222)."""
    rows = session.scalars(
        select(AgentRun)
        .where(AgentRun.workspace_id == principal.workspace_id)
        .order_by(AgentRun.created_at.desc(), AgentRun.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    repos = {row.id: _repository(row.inputs) for row in rows}
    hosts = repository_hosts(session, principal.workspace_id, repos.values())
    return [
        AgentRunSummary(
            id=row.id,
            status=row.status.value,
            tracker_ref=_tracker_ref(row.inputs),
            repository=repos[row.id],
            host=hosts.get(repos[row.id]),
            created_at=row.created_at,
            finished_at=row.completed_at,
        )
        for row in rows
    ]


@router.get("/runs/{run_id}", response_model=AgentRunView)
def get_run(store: StoreDep, principal: ReaderDep, run_id: uuid.UUID) -> AgentRunView:
    """Fetch a recorded agent run result with its steps (own workspace only).

    A governed run whose agent has not started answers ``pending``, with why (#793).
    """
    result = store.get(run_id, workspace_id=principal.workspace_id) or not_started(
        store.session, workspace_id=principal.workspace_id, run_id=run_id
    )
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"no agent run {run_id}")
    row = in_workspace(store.session, AgentRun, run_id, principal.workspace_id)
    repo = _repository(row.inputs) if row is not None else None
    host = repository_hosts(store.session, principal.workspace_id, [repo]).get(repo)
    return AgentRunView(**result.model_dump(), repository=repo, host=host)


_STATUS_CACHE = StatusCache()


def get_pull_request_client_factory() -> ClientFactory:
    """How a status read reaches GitHub (override in tests)."""
    return workspace_github_client


def get_pull_request_status_cache() -> StatusCache:
    return _STATUS_CACHE


@router.get("/runs/{run_id}/pull-request", response_model=PullRequestStatus)
def get_run_pull_request(
    session: SessionDep,
    principal: ReaderDep,
    run_id: uuid.UUID,
    client_for: Annotated[ClientFactory, Depends(get_pull_request_client_factory)],
    cache: Annotated[StatusCache, Depends(get_pull_request_status_cache)],
) -> PullRequestStatus:
    """The run's pull request: state, checks, reviews and what blocks its merge (#388)."""
    run = session.scalar(
        select(AgentRun).where(
            AgentRun.id == run_id, AgentRun.workspace_id == principal.workspace_id
        )
    )
    try:
        found = (
            run_pull_request_status(
                session,
                run,
                client_for=client_for,
                cache=cache,
                ttl=get_settings().pull_request_status_ttl_seconds,
            )
            if run is not None
            else None
        )
    except PullRequestUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="github_unavailable"
        ) from exc
    if found is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no pull request for run {run_id}"
        )
    return found


#: The task that bundles a run's branch from the worker's mirror (#638).
EXPORT_BRANCH_TASK = "scf.agent.export_branch"
#: How long a bundle request waits for the worker.
EXPORT_TIMEOUT_S = 60.0


@router.get(
    "/runs/{run_id}/branch-bundle",
    response_class=Response,
    responses={200: {"content": {"application/octet-stream": {}}}},
)
def export_run_branch(session: SessionDep, principal: ReaderDep, run_id: uuid.UUID) -> Response:
    """The run's branch as a git bundle, for a stack that does not push it (#638).

    Read like the run itself (own workspace only). The repository, the branch and
    its commit are the ones the run recorded; the ``X-SCF-Branch`` and
    ``X-SCF-Commit`` headers name them. The bundle holds the run's commits and
    needs its base commit, so fetch it into a clone of the repository.
    """
    run = session.scalar(
        select(AgentRun).where(
            AgentRun.id == run_id, AgentRun.workspace_id == principal.workspace_id
        )
    )
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"no agent run {run_id}")
    artifacts = (run.output or {}).get("artifacts") or {}
    repo = ((run.inputs or {}).get("context") or {}).get("repo_full_name")
    branch, head = artifacts.get("branch"), artifacts.get("head_commit")
    base = artifacts.get("base_commit")
    if not (repo and branch and head) or head == base:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"run {run_id} committed no branch"
        )
    pending = _celery_app().send_task(
        EXPORT_BRANCH_TASK,
        args=[str(run.workspace_id), str(repo), str(branch), str(head), base],
        queue=WORKER_QUEUE,
        expires=EXPORT_TIMEOUT_S,  # a request no one waits for any more is not run
    )
    try:
        answer = pending.get(timeout=EXPORT_TIMEOUT_S)
    except Exception as exc:  # a timeout, or the task failed: the worker could not answer
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="worker_unavailable"
        ) from exc
    finally:
        pending.forget()  # the bundle is the repository's code: drop it from the backend
    if "bundle" not in answer:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(answer.get("error")))
    return Response(
        content=base64.b64decode(answer["bundle"]),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="run-{run_id}.bundle"',
            "X-SCF-Branch": str(branch),
            "X-SCF-Commit": str(head),
        },
    )


@router.post("/runs/{run_id}/replay", response_model=ReplayRunResponse)
def replay_run(
    run_id: uuid.UUID,
    body: ReplayRunRequest,
    principal: ReaderDep,
    session: SessionDep,
) -> ReplayRunResponse:
    """Time-Travel Runs: replay ``RunRecording`` ``run_id`` and diff it vs. the tape.

    Loads the workspace-scoped cassette (404 for a missing or foreign-tenant
    recording), reconstructs it via ``RunCassette.from_dict``, then re-runs
    ``body.objective`` through a fresh ``AgentRunner`` wired with the
    replay-by-substitution wrappers — no live model or tool is ever touched.
    Read-only (``Permission.READ``): a replay never mutates the recording or
    produces a new persisted run.
    """
    row = session.execute(
        select(RunRecording).where(
            RunRecording.id == run_id,
            RunRecording.workspace_id == principal.workspace_id,
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no run recording {run_id}"
        )
    cassette = RunCassette.from_dict(row.cassette)
    outcome = replay_recording(cassette, body.objective)
    return ReplayRunResponse(
        run_recording_id=run_id,
        diverged=outcome.diverged,
        divergence=(
            ReplayDivergenceOut(
                boundary=outcome.divergence.boundary,
                index=outcome.divergence.index,
                name=outcome.divergence.name,
                expected=outcome.divergence.expected,
                actual=outcome.divergence.actual,
            )
            if outcome.divergence is not None
            else None
        ),
        steps=[
            ReplayCallDiffOut(
                boundary=step.boundary,
                index=step.index,
                name=step.name,
                matched=step.matched,
                recorded_digest=step.recorded_digest,
                replay_digest=step.replay_digest,
            )
            for step in outcome.steps
        ],
        result=outcome.result,
    )


@router.post("/runs/{run_id}/fork", response_model=ForkRunResponse)
def fork_run(
    run_id: uuid.UUID,
    body: ForkRunRequest,
    principal: RunnerPrincipalDep,
    session: SessionDep,
    model_factory: ForkModelFactoryDep,
) -> ForkRunResponse:
    """Time-Travel Runs: counterfactually fork ``RunRecording`` ``run_id``.

    Loads the workspace-scoped cassette (404 for a missing or foreign-tenant
    recording), reconstructs it, then replays the run up to ``body.fork_index``
    and lets it diverge: from the fork on, LLM completions run against a
    **different** model (``body.model``, built via the per-role
    ``model_client_factory`` seam, optionally with ``body.prompt_override``
    appended to the system prompt) and tool dispatches run live. Requires
    ``RUN_AGENT`` — a fork executes the agent (and, post-fork, real tools). If
    the *pre-fork* prefix no longer reproduces the tape the fork aborts and the
    divergence is reported (mirroring replay).
    """
    row = session.execute(
        select(RunRecording).where(
            RunRecording.id == run_id,
            RunRecording.workspace_id == principal.workspace_id,
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no run recording {run_id}"
        )
    cassette = RunCassette.from_dict(row.cassette)

    new_client: ModelClient = model_factory(body.model)
    if body.prompt_override:
        new_client = PromptOverrideModelClient(new_client, body.prompt_override)

    outcome = fork_recording(
        cassette,
        body.objective,
        fork_index=body.fork_index,
        new_client=new_client,
    )
    return ForkRunResponse(
        run_recording_id=run_id,
        fork_index=outcome.fork_index,
        model=body.model,
        diverged=outcome.diverged,
        divergence=(
            ReplayDivergenceOut(
                boundary=outcome.divergence.boundary,
                index=outcome.divergence.index,
                name=outcome.divergence.name,
                expected=outcome.divergence.expected,
                actual=outcome.divergence.actual,
            )
            if outcome.divergence is not None
            else None
        ),
        result=outcome.result,
    )


__all__ = [
    "AgentRunStore",
    "get_agent_runner",
    "get_agent_store",
    "get_fork_model_factory",
    "router",
]
