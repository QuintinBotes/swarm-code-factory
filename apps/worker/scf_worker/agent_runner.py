"""Agent-runner task (plan Task 1.9 — single-agent loop, background half).

Runs a structured :class:`~scf_contracts.AgentObjective` through the agent
runtime's plan -> act -> observe loop. Split so it is unit-testable without Celery
or a live model provider:

* :func:`run_objective` — pure: run an objective through an injected
  :class:`~scf_agent.AgentRunner` and return its :class:`AgentRunResult`.
* :func:`build_agent_runner` — build the default runner (offline-safe scripted
  model; a real BYOK ``ModelClient`` is configured per workspace). Behind
  ``SCF_RECORD_RUNS=1`` (default OFF) it additionally wires the two
  nondeterministic boundaries through the Time-Travel Runs recording wrappers
  (``scf_agent.replay``) and exposes the resulting cassette as
  ``runner.cassette``.
* :func:`persist_run_recording` — the cassette-persistence recorder sink:
  redacts the cassette, offloads oversized tool outputs to an
  :class:`~scf_agent.sandbox.base.ArtifactStore`, and inserts an append-only
  :class:`~scf_db.models.RunRecording` row.
* :func:`run_agent_task` — the thin Celery task that builds the runner, runs,
  and (best-effort) persists the recording when enabled.
* :func:`prepare_run`, :func:`execute_run`, :func:`close_out_run` — the run's
  three phases (#238). Prepare and close-out need privileged credentials and stay
  in the worker; execute is the loop a separate run process can own
  (``scf_worker.run_main``).
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import yaml
from sqlalchemy.orm import Session

from scf_agent import AgentRunner
from scf_agent.budget import DEFAULT_RUN_TOKEN_BUDGET, BudgetedModelClient
from scf_agent.multi_repo import _diff_stat
from scf_agent.providers import (
    LocalCliBridgeClient,
    LocalCliModelClient,
    ModelClientConfig,
    ModelClientError,
    ModelClientUnavailable,
    ModelCreditExhausted,
    ProviderName,
    ResilientModelClient,
    build_model_client,
)
from scf_agent.replay import RecordingModelClient, RecordingToolRegistry, RunCassette
from scf_agent.replay.cassette import canonical_json
from scf_agent.runtime import DEFAULT_MAX_ITERATIONS, MAX_ITERATIONS_SETTING
from scf_agent.sandbox import _git
from scf_agent.sandbox.base import ArtifactStore
from scf_agent.sandbox.output import cap_output
from scf_agent.testing import ScriptedModelClient, finish_response
from scf_agent.tools import ToolRegistry
from scf_auth.redaction import SecretRedactor
from scf_contracts import (
    AgentObjective,
    AgentRunResult,
    ExecutionMode,
    ModelClient,
    RepoChangeSet,
    RunEventDraft,
    RunEventType,
    RunStatus,
    RunStopReason,
    Step,
    UnmetCriterion,
)
from scf_contracts.env import getenv
from scf_contracts.run_context import (
    CRITERIA_KEY,
    MODEL_FALLBACK_KEY,
    POLICY_SHA256_KEY,
    REPOSITORIES_KEY,
)
from scf_db.models import AgentRun, RunRecording, Task
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_db.models.enums import SandboxKind as DbSandboxKind
from scf_db.session import create_session_factory
from scf_db.task_board import agent_run_ended, agent_run_started
from scf_obs.genai import agent_span
from scf_worker.celery_app import RELIABILITY, celery_app
from scf_worker.criterion_proof import NO_TESTS_COMMAND, PROVEN, proof_summary, prove_criteria
from scf_worker.dispatch import RepositoryUnavailable, resolve_run_repository
from scf_worker.finalizer import push_and_open_pr, push_branch, workspace_credentials
from scf_worker.held_out_check import changed_test_hooks
from scf_worker.model_fallback import (
    BUILDER,
    fallback_record,
    resilient_client,
    with_fallback,
)
from scf_worker.multi_repo_run import (
    prepared_repositories,
    repository_objectives,
    repository_results,
    spans_repositories,
    with_repositories,
)
from scf_worker.observability import process_usage_meter
from scf_worker.observability.cost import MeteredModelClient, RunCostScope
from scf_worker.observability.genai import TracedModelClient, TracedToolRegistry
from scf_worker.reliability import AGENT_RUN_SOFT_TIME_LIMIT_ENV, ScfTask
from scf_worker.review_rules import (
    POLICY_COMMIT_KEY,
    pin_policy_commit,
    policy_at,
    policy_ref,
    policy_sha256,
)
from scf_worker.risk_classification import classify_change
from scf_worker.run_events import terminal_drafts
from scf_worker.run_executor import INLINE, configured_executor
from scf_worker.run_record import EXECUTOR_KEY, InProcessRunRecord, RunRecord
from scf_worker.run_workspace import (
    REVISION_BRANCH_KEY,
    STATION_KEY,
    CheckRun,
    RunWorkspace,
    SetupFailed,
    ToolchainMissing,
    prepared_workspace,
    run_declared_checks,
)

if TYPE_CHECKING:
    from scf_api.services.observability_analytics_service import ObservabilityAnalyticsService

__all__ = [
    "PreparedRun",
    "build_agent_runner",
    "cached_spend_cap",
    "close_out_run",
    "execute_run",
    "persist_run_recording",
    "prepare_run",
    "run_agent_task",
    "run_max_iterations",
    "run_objective",
    "spend_cap_guard",
    "with_tests_command",
]

logger = logging.getLogger("scf.agent_runner")

#: Tries at the outcome write, with a linear backoff between them (#514).
OUTCOME_WRITE_ATTEMPTS = 3
OUTCOME_RETRY_DELAY_S = 1.0

#: The most characters of an exception message a run's error keeps (#529).
_ERROR_TEXT_CAP = 500

#: Cap (bytes) beyond which a recorded tool-call output is truncated inline and
#: offloaded to the ``ArtifactStore`` (mirrors ``SCF_SANDBOX_OUTPUT_CAP_BYTES``).
_RECORDING_OUTPUT_CAP_BYTES = 262144


def run_objective(runner: AgentRunner, objective: AgentObjective) -> AgentRunResult:
    """Run ``objective`` through ``runner`` (plan -> act -> observe)."""
    return runner.run(objective)


def _scripted_client() -> ScriptedModelClient:
    """The offline-safe deterministic client used when no BYOK creds are present."""
    return ScriptedModelClient(
        responses=[],
        default=finish_response(
            "Objective acknowledged; no offline model actions were required.",
            confidence=0.9,
        ),
    )


def _default_redactor() -> Callable[[str], str]:
    """The shared secret redactor (``scf_api``), or identity if unavailable."""
    try:
        from scf_api.observability.redaction import redact_text
    except Exception:  # pragma: no cover - scf_api always present in the worker
        return lambda value: value
    return redact_text


class _RecordableAgentRunner(AgentRunner):
    """An ``AgentRunner`` that carries its (possibly ``None``) recording cassette.

    A local subclass — not a change to ``runtime.py`` — purely so
    ``runner.cassette`` is a properly typed attribute the worker can read after
    a run; ``AgentRunner`` itself needs no change since both nondeterministic
    boundaries are already constructor-injected (record/replay wraps the
    injected ``model``/``tools`` from the outside).
    """

    def __init__(
        self,
        model: ModelClient,
        *,
        tools: ToolRegistry | None = None,
        cassette: RunCassette | None = None,
        repo_root: Path | None = None,
        on_step: Callable[[Step], None] | None = None,
        max_iterations: int = DEFAULT_MAX_ITERATIONS,
        budget: BudgetedModelClient | None = None,
    ) -> None:
        super().__init__(
            model, tools=tools, repo_root=repo_root, on_step=on_step, max_iterations=max_iterations
        )
        self.cassette = cassette
        self.budget = budget


def _recording_enabled() -> bool:
    """``SCF_RECORD_RUNS=1`` opt-in (default OFF) — the Time-Travel Runs recorder."""
    return getenv("SCF_RECORD_RUNS") == "1"


def _run_token_budget() -> int:
    """``SCF_AGENT_RUN_TOKEN_BUDGET`` — the hard per-run token cap (ADR-0008)."""
    raw = getenv("SCF_AGENT_RUN_TOKEN_BUDGET", "").strip()
    return int(raw) if raw else DEFAULT_RUN_TOKEN_BUDGET


def run_max_iterations(objective: AgentObjective) -> int:
    """The run's tool-turn cap (#637): the repository policy's, else the setting's.

    ``max_iterations`` in the ``.forge/policy.yaml`` the run reads its policy from (#681) wins, so a
    large repository can allow more; else ``SCF_AGENT_MAX_ITERATIONS``, else
    :data:`DEFAULT_MAX_ITERATIONS`. A policy that cannot be read keeps the setting:
    the token budget and the time limit still bound the run.
    """
    repo_path = objective.context.get("repo_path")
    if repo_path:
        try:
            policy = policy_at(Path(str(repo_path)), policy_ref(objective))
        except (ValueError, yaml.YAMLError, OSError, subprocess.SubprocessError):
            logger.warning("repository policy unreadable; max_iterations from the setting")
            policy = None
        if policy is not None and policy.max_iterations is not None:
            return policy.max_iterations
    raw = getenv(MAX_ITERATIONS_SETTING, "").strip()
    return int(raw) if raw else DEFAULT_MAX_ITERATIONS


#: The objective context key that gives a run its own USD spend cap (#230).
RUN_COST_CAP_KEY = "cost_cap_usd"

#: How long a hard-cap reading is reused before the next model call re-reads it (#230).
SPEND_CAP_TTL_SECONDS = 5.0


def _run_cost_cap(objective: AgentObjective) -> float | None:
    """The run's own USD cap from ``context["cost_cap_usd"]``; a cap only ever restricts."""
    raw = objective.context.get(RUN_COST_CAP_KEY)
    return None if raw is None else float(raw)


def spend_cap_guard(
    caps: ObservabilityAnalyticsService,
    *,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID | None,
    repository: str | None = None,
    task_id: uuid.UUID | None = None,
    ttl: float = SPEND_CAP_TTL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[], str | None]:
    """A check of the hard caps that cover a run, cached for ``ttl``.

    A known hard cap whose ledger cannot be read stops the run; a budget store that
    cannot be read shows no cap, so a workspace with no hard cap never fails a run here
    (admission refused it already).
    """

    def read() -> str | None:
        refusal = caps.hard_cap_refusal(
            workspace_id=workspace_id,
            project_id=project_id,
            repository=repository,
            task_id=task_id,
            refuse_unreadable_store=False,
        )
        return refusal.reason if refusal is not None else None

    return cached_spend_cap(read, ttl=ttl, clock=clock)


def cached_spend_cap(
    read: Callable[[], str | None],
    *,
    ttl: float = SPEND_CAP_TTL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[], str | None]:
    """``read`` (why a hard cap is spent, or ``None``) at most once per ``ttl``.

    One read per ``ttl`` at most, however fast the loop calls the model; a spent cap
    stays spent for the rest of the run.
    """
    read_at: float | None = None
    reason: str | None = None

    def check() -> str | None:
        nonlocal read_at, reason
        now = clock()
        if reason is None and (read_at is None or now - read_at >= ttl):
            read_at = now
            reason = read()
        return reason

    return check


def _run_spend_cap(run: PreparedRun) -> Callable[[], str | None]:
    """The hard-cap check for a persisted run, read through the worker's database."""
    from scf_api.services.observability_analytics_service import build_analytics_service
    from scf_db.models import Task

    factory = create_session_factory()
    project_id = None
    if run.objective.task_id is not None:
        try:
            with factory() as session:
                task = session.get(Task, run.objective.task_id)
                project_id = task.project_id if task is not None else None
        except Exception:  # an unreadable store holds no cap to enforce; admission checked
            logger.exception("could not read the task of run %s for its spend caps", run.run_id)
    return spend_cap_guard(
        build_analytics_service(factory),
        workspace_id=run.workspace_id,
        project_id=project_id,
        repository=run.objective.context.get("repo_full_name"),
        task_id=run.objective.task_id,
    )


def configured_model() -> str | None:
    """The model the environment names for agent runs; ``None`` when none is (#173)."""
    config = ModelClientConfig.from_env()
    return config.model if config is not None else None


def assisted_model(client: ModelClient, pinned: str | None) -> str | None:
    """The model ``client`` runs, which each commit's ``Assisted-by:`` names (#214).

    Never a guess: the scripted client runs no model, and a local CLI runs its own
    (``local-cli:<cli>``) whatever the objective pins. A provider's client runs the
    pinned model, else the configured one it was built with.
    """
    if isinstance(client, ScriptedModelClient):
        return None
    if isinstance(client, ResilientModelClient):
        if client.fell_back:
            return client.model
        if not isinstance(client.inner, LocalCliModelClient | LocalCliBridgeClient):
            return pinned or client.model
        client = client.inner
    if isinstance(client, LocalCliModelClient | LocalCliBridgeClient):
        return client._model_id
    return pinned or configured_model()


def _scripted_agent_allowed() -> bool:
    """``SCF_ALLOW_SCRIPTED_AGENT`` — the same opt-in the API's agent router honours."""
    return getenv("SCF_ALLOW_SCRIPTED_AGENT", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _resolve_model_client(model_client: ModelClient | None) -> ModelClient:
    """Resolution order documented on :func:`build_agent_runner`."""
    if model_client is not None:
        return model_client
    config = ModelClientConfig.from_env()
    if config is not None:
        try:
            client: ModelClient = (
                build_model_client(config, redactor=_default_redactor())
                if config.provider is ProviderName.local_cli
                else resilient_client(config)
            )
            return with_fallback(
                client, BUILDER, provider=config.provider.value, model=config.model
            )
        except ModelClientError:
            # Provider SDK/extra absent (``ModelClientUnavailable``), or the
            # provider is configured but unusable — e.g. a local-CLI bridge
            # URL with a blank ``SCF_CLI_BRIDGE_TOKEN``, which is the
            # operator guide's three-variable setup with one line forgotten
            # and which ``LocalCliBridgeClient.__init__`` rejects with the
            # parent ``ModelClientError``. Catching the parent covers both;
            # catching only the subclass turned that typo into an unhandled
            # exception in the worker instead of the documented degrade.
            # A configured lane that cannot build a client falls through to the
            # same explicit-opt-in check as an unconfigured one below.
            pass
    if not _scripted_agent_allowed():
        # ADR-0007: a run that cannot reach a model must fail, not report canned
        # success. The API's agent router refuses the same way (503).
        raise ModelClientUnavailable(
            "no usable model provider for this agent run. Set SCF_MODEL_PROVIDER and a "
            "BYOK key, or SCF_ALLOW_SCRIPTED_AGENT=1 for canned development output."
        )
    # Reached once per run when canned output was explicitly allowed: keep it loud
    # so nobody mistakes scripted output for a real run.
    logger.warning(
        "No live model provider resolved; falling back to the offline "
        "ScriptedModelClient (canned, deterministic output — not a real agent "
        "run). Set SCF_MODEL_PROVIDER (anthropic|openai) and a BYOK key "
        "(ANTHROPIC_API_KEY / OPENAI_API_KEY, or SCF_MODEL_API_KEY) to run a "
        "real provider."
    )
    return _scripted_client()


def _provider_label(resolved: ModelClient) -> str:
    """The provider ``resolved`` calls, as spans and the cost ledger name it."""
    if isinstance(resolved, ResilientModelClient):
        return resolved.provider
    if isinstance(resolved, LocalCliModelClient | LocalCliBridgeClient):
        return ProviderName.local_cli.value
    config = None if isinstance(resolved, ScriptedModelClient) else ModelClientConfig.from_env()
    return config.provider.value if config is not None else "scf.scripted"


def traced_model_client(client: ModelClient, resolved: ModelClient) -> TracedModelClient:
    """``client`` with an inference span per call, labelled from the ``resolved`` client (#213).

    shortcut: after a fallback (#944) the span's provider is still the first one; its
    response model and cost are right. Read the label per call when spans are split by it.
    """
    return TracedModelClient(
        client, provider=_provider_label(resolved), model=assisted_model(resolved, None)
    )


def metered_model_client(client: ModelClient, scope: RunCostScope | None) -> ModelClient:
    """``client`` recording each call in the cost ledger through ``scope`` (#467, #472).

    Canned scripted output calls no model, so it is never recorded.
    """
    if scope is None or isinstance(client, ScriptedModelClient):
        return client
    return MeteredModelClient(
        client, scope, provider=_provider_label(client), model=assisted_model(client, None)
    )


def build_agent_runner(
    *,
    workspace_id: uuid.UUID | None = None,
    model_client: ModelClient | None = None,
    tools: ToolRegistry | None = None,
    repo_root: Path | None = None,
    token_budget: int | None = None,
    on_step: Callable[[Step], None] | None = None,
    genai_spans: bool = False,
    cost_cap_usd: float | None = None,
    spend_cap: Callable[[], str | None] | None = None,
    cost_scope: RunCostScope | None = None,
    max_iterations: int = DEFAULT_MAX_ITERATIONS,
) -> _RecordableAgentRunner:
    """Build the agent runner, resolving a real BYOK ``ModelClient`` when possible.

    Resolution order:

    1. an explicitly injected ``model_client`` (tests / DI);
    2. a real provider client when ``SCF_MODEL_PROVIDER`` + a BYOK key are in
       the environment (the integration lane) and the provider SDK is installed;
    3. otherwise the offline deterministic :class:`ScriptedModelClient`, so the
       worker still runs end-to-end (degraded, network-free).

    ``workspace_id`` is accepted for the per-workspace vault path (resolved via
    ``scf_api.auth.service.resolve_model_client``); the env path above is the
    integration-lane default and takes precedence when configured.

    When ``SCF_RECORD_RUNS=1`` (default OFF), the resolved model client and a
    fresh (empty) tool registry are wrapped with the Time-Travel Runs recording
    wrappers (``scf_agent.replay.RecordingModelClient`` /
    ``RecordingToolRegistry``) bound to a new ``RunCassette`` seeded with a
    redacted env snapshot; the runtime itself (``AgentRunner``) needs no change
    since both boundaries are already constructor-injected. The resulting
    cassette is exposed as ``runner.cassette`` (``None`` when recording is
    disabled) for a caller to persist via :func:`persist_run_recording`.

    ``genai_spans`` wraps both boundaries, outermost, in the GenAI span wrappers
    (#213); the caller opens the run's agent span.

    ``cost_cap_usd`` and ``spend_cap`` stop the run at a currency cap, beside the
    token budget (#230); they apply only with a ``token_budget``.
    ``cost_scope`` records each model call in the cost ledger (#467), innermost so
    only calls that reached the provider are recorded. Canned scripted output calls
    no model, so it is not recorded.
    """
    del workspace_id  # env-based resolution below; vault path lives in the API
    resolved = _resolve_model_client(model_client)
    client = metered_model_client(resolved, cost_scope)
    budget = None
    if token_budget is not None:
        client = budget = BudgetedModelClient(
            client, max_tokens=token_budget, max_cost_usd=cost_cap_usd, spend_cap=spend_cap
        )
    registry = tools if tools is not None else ToolRegistry()

    cassette = None
    if _recording_enabled():
        cassette = RunCassette.with_env(os.environ, redactor=SecretRedactor())
        client = RecordingModelClient(client, cassette)
        # ``RecordingToolRegistry`` is a duck-typed ``ToolRegistry`` facade (delegates
        # every attribute it does not itself intercept) rather than a nominal
        # subclass — see its docstring in ``scf_agent.replay.recorder``.
        registry = cast(ToolRegistry, RecordingToolRegistry(registry, cassette))
    if genai_spans:
        client = traced_model_client(client, resolved)
        registry = cast(ToolRegistry, TracedToolRegistry(registry))
    return _RecordableAgentRunner(
        client,
        tools=registry,
        cassette=cassette,
        repo_root=repo_root,
        on_step=on_step,
        max_iterations=max_iterations,
        budget=budget,
    )


def _shape_cassette_for_persistence(
    cassette: RunCassette,
    *,
    redactor: SecretRedactor,
    artifact_store: ArtifactStore | None,
    cap_bytes: int = _RECORDING_OUTPUT_CAP_BYTES,
) -> dict[str, Any]:
    """Redact + cap-and-offload a cassette snapshot before it is persisted.

    Every string in ``cassette.to_dict()`` is passed through ``redactor`` first
    (secrets never land on the tape). Oversized recorded tool-call outputs are
    then capped at ``cap_bytes``: the inline copy is truncated and, when
    ``artifact_store`` is supplied, the full (already-redacted) text is
    offloaded and referenced by an ``output_artifact_ref`` key — mirroring
    ``CommandOutput.stdout_artifact_ref`` (``scf_agent.sandbox.output.cap_output``).
    """
    shaped = redactor.redact_value(cassette.to_dict())
    for call in shaped.get("tool_calls", []):
        result = call.get("result")
        if not isinstance(result, dict):
            continue
        output = result.get("output")
        if not isinstance(output, str):
            continue
        capped, ref = cap_output(
            output,
            cap_bytes=cap_bytes,
            store=artifact_store,
            key=f"run-recording/{call.get('index')}-{uuid.uuid4().hex}.output.txt",
        )
        result["output"] = capped
        if ref is not None:
            result["output_artifact_ref"] = ref
    return shaped


def persist_run_recording(
    session: Session,
    cassette: RunCassette,
    *,
    workspace_id: uuid.UUID,
    agent_run_id: uuid.UUID | None = None,
    workflow_run_id: uuid.UUID | None = None,
    redactor: SecretRedactor | None = None,
    artifact_store: ArtifactStore | None = None,
) -> RunRecording:
    """Persist a recorded cassette as an append-only ``RunRecording`` row.

    The cassette-persistence recorder sink for Time-Travel Runs: the cassette is
    redacted and its oversized tool outputs offloaded (see
    :func:`_shape_cassette_for_persistence`), the shaped result is content-hashed
    (sha256 of its canonical JSON), and the row is inserted + flushed (never
    updated afterwards — ``RunRecording`` is append-only, enforced on Postgres by
    ``attach_immutability_trigger``). Committing is the caller's responsibility.
    """
    shaped = _shape_cassette_for_persistence(
        cassette, redactor=redactor or SecretRedactor(), artifact_store=artifact_store
    )
    content_hash = _sha256(canonical_json(shaped))
    model = cassette.llm_calls[-1].model if cassette.llm_calls else None
    row = RunRecording(
        workspace_id=workspace_id,
        agent_run_id=agent_run_id,
        workflow_run_id=workflow_run_id,
        cassette=shaped,
        model=model,
        content_hash=content_hash,
    )
    session.add(row)
    session.flush()
    return row


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _opt_uuid(value: Any) -> uuid.UUID | None:
    return uuid.UUID(str(value)) if value else None


def _maybe_persist_recording(runner: AgentRunner, objective: dict[str, Any]) -> None:
    """Best-effort: persist ``runner.cassette`` when recording produced one.

    Requires ``objective["context"]["workspace_id"]`` to scope the row (there is
    no durable ``AgentRun``/``WorkflowRun`` linkage wired into this Celery task
    yet — PARKED pending that integration); missing identity or a DB error is
    logged and swallowed rather than raised, since recording is an
    observability side-channel and must never fail the run itself (mirrors the
    fail-open ``audit.record`` sink in ``tasks/audit.py``).
    """
    cassette = getattr(runner, "cassette", None)
    if cassette is None:
        return
    context = objective.get("context") or {}
    raw_workspace_id = context.get("workspace_id")
    if not raw_workspace_id:
        logger.debug("SCF_RECORD_RUNS=1 but no context.workspace_id — skipping persist")
        return
    try:
        workspace_id = uuid.UUID(str(raw_workspace_id))
        session_factory = create_session_factory()
        with session_factory() as session:
            persist_run_recording(
                session,
                cassette,
                workspace_id=workspace_id,
                agent_run_id=_opt_uuid(context.get("agent_run_id")),
                workflow_run_id=_opt_uuid(context.get("workflow_run_id")),
            )
            session.commit()
    except Exception:
        logger.exception("failed to persist run recording (non-fatal)")


@celery_app.task(
    bind=True,
    base=ScfTask,
    name="scf.agent.run",
    # Its own limits, not every task's 300 s: a run makes many slow model calls (#635).
    soft_time_limit=RELIABILITY.agent_run_soft_time_limit,
    time_limit=RELIABILITY.agent_run_time_limit,
)
def run_agent_task(
    self: ScfTask,
    objective: dict[str, Any],
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Celery entrypoint: run an agent objective and return its result.

    ``idempotency_key`` (defaulting to the objective's ``task_id``) guards against
    a re-delivered / retried enqueue starting a second run: the duplicate returns
    a ``{"deduplicated": True}`` marker instead of re-invoking the model loop.
    A delivery after the run's worker died fails the run (#806).
    """
    from celery.exceptions import SoftTimeLimitExceeded

    dedup_key = idempotency_key or objective.get("task_id")
    if self.is_duplicate(dedup_key):
        return {"deduplicated": True, "idempotency_key": dedup_key}
    refused = _refuse_ungoverned_run(AgentObjective.model_validate(objective))
    if refused is not None:
        return refused.model_dump(mode="json")
    executor = configured_executor()
    if executor != INLINE:
        # #239: the run's own unit runs the loop; the worker never runs it instead.
        from scf_worker.launched_runs import launch_run

        return launch_run(AgentObjective.model_validate(objective), executor)
    lost = _fail_lost_run(AgentObjective.model_validate(objective))
    if lost is not None:
        return lost.model_dump(mode="json")
    if objective.get("execution_mode") == ExecutionMode.SUPERVISED_MULTI_AGENT.value:
        # Task 17 (F27): a supervised-mode objective is driven by the
        # deterministic multi-agent Supervisor, never a single AgentRunner.
        # SCF_RECORD_RUNS is a documented no-op on this branch (see the
        # scf_worker.multi_agent module docstring).
        from scf_worker.multi_agent import run_supervised_objective, with_parent_run_id

        parsed = with_parent_run_id(AgentObjective.model_validate(objective))
        workspace_id = _opt_uuid(parsed.context.get("workspace_id"))
        supervised = PreparedRun(
            parsed,
            uuid.UUID(str(parsed.context["parent_agent_run_id"])),
            workspace_id or uuid.UUID(int=0),
            persisted_row=workspace_id is not None,
            events=None,
        )
        try:
            with _closed_out_on_failure(supervised):  # else its row stays running (#869)
                result = run_supervised_objective(parsed)
        except SoftTimeLimitExceeded:
            return {
                "escalated": True,
                "reason": "soft_time_limit_exceeded",
                "idempotency_key": dedup_key,
            }
        return result.model_dump(mode="json")
    try:
        result, _ = run_agent_objective(AgentObjective.model_validate(objective))
    except SoftTimeLimitExceeded:
        # The run is already recorded ESCALATED, so its message is done with.
        return {
            "escalated": True,
            "reason": "soft_time_limit_exceeded",
            "idempotency_key": dedup_key,
        }
    return result.model_dump(mode="json")


def _refuse_ungoverned_run(objective: AgentObjective) -> AgentRunResult | None:
    """Refuse, without running it, a repository-changing run outside development (#277).

    Admission refuses it first (``create_and_enqueue_run``); this holds for anything
    already enqueued. The refusal is recorded on the run's row when it has one.
    """
    from scf_api.services.agent_dispatch import UngovernedRunRefused, refuse_ungoverned

    try:
        refuse_ungoverned(objective)
    except UngovernedRunRefused as exc:
        context = objective.context
        run_id = _opt_uuid(context.get("agent_run_id"))
        refused = AgentRunResult(
            run_id=run_id, task_id=objective.task_id, status=RunStatus.FAILED, error=exc.reason
        )
        _record_terminal(
            objective,
            run_id or uuid.uuid4(),
            _opt_uuid(context.get("workspace_id")) or uuid.UUID(int=0),
            refused,
            events=None,
            persisted_row=run_id is not None,
        )
        return refused
    return None


#: The error of a run whose message came again after its worker died (#806).
WORKER_LOST = "worker_lost: the worker stopped before the run ended"


def _fail_lost_run(objective: AgentObjective) -> AgentRunResult | None:
    """Fail a run that an earlier delivery started and its worker died before ending (#806).

    It isn't run again: a run that exhausts its worker's memory would do so each time,
    and the first attempt may already have pushed its work.
    """
    run_id = _opt_uuid(objective.context.get("agent_run_id"))
    workspace_id = _opt_uuid(objective.context.get("workspace_id"))
    if run_id is None or workspace_id is None:
        return None
    try:
        with create_session_factory()() as session:
            row = session.get(AgentRun, run_id)
            if row is None or row.workspace_id != workspace_id:
                return None
            if row.status is not DbRunStatus.RUNNING:
                return None
    except Exception:
        logger.exception("could not check whether agent run %s was started before", run_id)
        return None
    failed = AgentRunResult(
        run_id=run_id, task_id=objective.task_id, status=RunStatus.FAILED, error=WORKER_LOST
    )
    _record_terminal(
        objective,
        run_id,
        workspace_id,
        failed,
        events=_event_sink(run_id, workspace_id),
        persisted_row=True,
    )
    return failed


def run_agent_objective(
    parsed: AgentObjective, *, deliver: bool = True
) -> tuple[AgentRunResult, AgentObjective]:
    """Run one agent objective: the body the Celery task and ``scf.run_agent`` share.

    The three phases in order (#238): :func:`prepare_run`, :func:`execute_run` and
    :func:`close_out_run`. ``deliver`` pushes the branch and opens the pull request;
    a workflow run opens its own through ``scf.open_pr_with_spec_traceability``.
    Returns the result and the objective with its repository resolved. A failure,
    or Celery's soft time limit, is recorded on the run and then re-raised.
    """
    run, refused = prepare_run(parsed)
    result = refused
    if result is None:
        with _closed_out_on_failure(run):
            persisted = run.persisted_row
            spend_cap = _run_spend_cap(run) if persisted else None
            scope = _run_cost_scope(parsed, run.run_id, run.workspace_id) if persisted else None
            result = execute_run(run, spend_cap=spend_cap, cost_scope=scope)
    close_out_run(run, result, deliver=deliver)
    return result, run.objective


@dataclass
class PreparedRun:
    """A run the worker has prepared: its identity, repository and event stream."""

    objective: AgentObjective
    run_id: uuid.UUID
    workspace_id: uuid.UUID
    persisted_row: bool
    events: RunRecord | None
    #: The loop's steps as they are made, so a run stopped part way keeps its trace (#635).
    steps: list[Step] = field(default_factory=list)


def prepare_run(parsed: AgentObjective) -> tuple[PreparedRun, AgentRunResult | None]:
    """Before the loop, in the worker: the started stamp and the run's repository.

    A persisted run (``context["agent_run_id"]``) is marked started and streams its
    events. Resolving the repository fetches the mirror with source-control
    application credentials, so it stays here. Returns the refusal to close out
    when the repository is unavailable.
    """
    context = parsed.context
    persisted_row = context.get("agent_run_id") is not None
    run_id = _opt_uuid(context.get("agent_run_id")) or uuid.uuid4()
    workspace_id = _opt_uuid(context.get("workspace_id")) or uuid.UUID(int=0)
    if persisted_row:
        _mark_started(run_id, workspace_id)
    events = _event_sink(run_id, workspace_id) if persisted_row else None
    run = PreparedRun(parsed, run_id, workspace_id, persisted_row, events)
    with _closed_out_on_failure(run):
        try:
            if spans_repositories(parsed):
                each = repository_objectives(parsed)
                run.objective = with_repositories(parsed, [_resolved(sub) for sub in each])
            else:
                run.objective = _resolved(parsed)
        except RepositoryUnavailable as exc:
            return run, AgentRunResult(
                run_id=run_id, task_id=parsed.task_id, status=RunStatus.FAILED, error=str(exc)
            )
    return run, None


def _resolved(objective: AgentObjective) -> AgentObjective:
    return with_tests_command(pin_policy_commit(resolve_run_repository(objective)))


def with_tests_command(objective: AgentObjective) -> AgentObjective:
    """``objective`` with its repository's ``tests_command`` in context (#384).

    The builder maps each criterion to test ids the gate appends to that command, so
    it needs the command to write ids in the form it accepts. Unchanged without
    criteria, a resolved repository or a declared command.
    """
    repo_path = objective.context.get("repo_path")
    if not objective.acceptance_criteria or not repo_path:
        return objective
    try:
        policy = policy_at(Path(str(repo_path)), policy_ref(objective))
    except (ValueError, yaml.YAMLError):
        return objective  # the gate pauses on an unreadable policy; nothing to tell
    if policy is None or not policy.tests_command:
        return objective
    context = {**objective.context, "tests_command": policy.tests_command}
    return objective.model_copy(update={"context": context})


def execute_run(
    run: PreparedRun,
    *,
    persist_recording: bool = True,
    spend_cap: Callable[[], str | None] | None = None,
    cost_scope: RunCostScope | None = None,
) -> AgentRunResult:
    """The loop: workspace, model loop, step events and (best effort) recording.

    ``spend_cap`` checks the hard caps over the run's scope before each model call
    (#230), and ``cost_scope`` records each model call in the cost ledger (#467); a
    run process, which holds no database credential, passes both over its run record
    (#472).

    Needs model access, the run's event stream and the sandbox, never source-control
    application credentials. The agent works in a per-run worktree of the resolved
    repository; the run branch outlives it for close-out to deliver.
    """
    # A run process is handed its stored inputs, which lack what prepare_run resolved.
    parsed, events = with_tests_command(pin_policy_commit(run.objective)), run.events
    # Resolved first, so each commit names the model this client runs (#214).
    client = _resolve_model_client(None)
    if events is not None:
        record_model_events(client, events, role=BUILDER)
    if parsed.run_kind == "report":
        from scf_worker.report_run import finish_report, report_workspace

        workspaces = report_workspace(parsed, run_id=run.run_id, workspace_id=run.workspace_id)
    else:
        prepare = prepared_repositories if spans_repositories(parsed) else prepared_workspace
        workspaces = prepare(
            parsed,
            run_id=run.run_id,
            workspace_id=run.workspace_id,
            model=lambda: assisted_model(client, parsed.model),
        )
    token_budget = _run_token_budget()
    station = parsed.context.get(STATION_KEY)
    if isinstance(station, dict) and station.get("max_tokens") is not None:
        token_budget = min(token_budget, int(station["max_tokens"]))
    with workspaces as workspace:
        if events is not None:
            events.emit(
                RunEventDraft(
                    type=RunEventType.THREAD_STARTED,
                    summary=parsed.objective[:120],
                    payload={
                        "repo": parsed.context.get("repo_full_name"),
                        "branch": (workspace.branch or None) if workspace else None,
                    },
                )
            )
        runner = build_agent_runner(
            model_client=client,
            tools=workspace.tools if workspace else None,
            repo_root=workspace.path if workspace else None,
            token_budget=token_budget,
            on_step=lambda step: _keep_step(run, step),
            genai_spans=True,
            cost_cap_usd=_run_cost_cap(parsed),
            spend_cap=spend_cap,
            cost_scope=cost_scope,
            max_iterations=run_max_iterations(parsed),
        )
        with agent_span(run_id=run.run_id, workspace_id=run.workspace_id):
            try:
                result = run_objective(runner, parsed)
            except Exception:  # a time limit too: the worktree goes with the run
                for one in _each_workspace(workspace):
                    keep_unfinished_work(one, "interrupted")
                raise
        fell_back = fallback_record(client)
        if fell_back is not None:  # the reviewer must be independent of this model too (#944)
            result.artifacts[MODEL_FALLBACK_KEY] = fell_back
        if isinstance(station, dict) and runner.budget is not None:
            result.artifacts["budget_tokens"] = runner.budget.used_tokens
        if parsed.run_kind == "report":
            finish_report(result, workspace)
        elif workspace is not None:
            _record_work(result, parsed, workspace)
            if workspace.repositories:
                _record_repositories(result, parsed, workspace)
    if persist_recording:
        _maybe_persist_recording(runner, parsed.model_dump(mode="json"))
    return result


def _each_workspace(workspace: RunWorkspace | None) -> list[RunWorkspace | None]:
    if workspace is None or not workspace.repositories:
        return [workspace]
    return [one for _, one in workspace.repositories]


def _record_work(result: AgentRunResult, parsed: AgentObjective, workspace: RunWorkspace) -> None:
    """Record in ``result`` the branch and commits the run left in one repository."""
    if result.status is not RunStatus.SUCCEEDED:
        wip = keep_unfinished_work(workspace, result.status.value)
        if wip:
            result.artifacts["wip_commit"] = wip
    # The branch outlives the worktree; close-out delivers it.
    result.artifacts["branch"] = workspace.branch
    tree, git_dir = workspace.path, workspace.git_dir
    head = _git(tree, "rev-parse", "HEAD", git_dir=git_dir).stdout.strip()
    result.artifacts["head_commit"] = head
    base = workspace.base_commit
    if parsed.context.get(REVISION_BRANCH_KEY):
        # It continued on the run's earlier commits: the change is all of them (#1071).
        base = _git(tree, "merge-base", policy_ref(parsed), head, git_dir=git_dir).stdout.strip()
    result.artifacts["base_commit"] = base
    # The run's checks read the policy where its preflight did (#681).
    result.artifacts[POLICY_COMMIT_KEY] = policy_ref(parsed)
    if digest := policy_sha256(Path(str(parsed.context["repo_path"])), policy_ref(parsed)):
        result.artifacts[POLICY_SHA256_KEY] = digest
    if head != base:  # the run committed: record what (#533)
        diff = f"{base}..{head}"
        result.repo_change_sets = [
            RepoChangeSet(
                repo=str(parsed.context.get("repo_full_name") or ""),
                branch_name=workspace.branch,
                base_commit_sha=base,
                head_commit_sha=head,
                changed_files=_git(
                    tree, "diff", "--name-only", diff, git_dir=git_dir
                ).stdout.splitlines(),
                diff_stat=_diff_stat(tree, base, git_dir),
                has_changes=True,
            )
        ]
    # When the change's first commit was authored: the start of its lead time (#227).
    authored = _git(
        tree,
        "log",
        "--reverse",
        "--format=%aI",
        f"{base}..HEAD",
        git_dir=git_dir,
    ).stdout.split()
    if authored:
        result.artifacts["first_commit_at"] = authored[0]
    if workspace.setup is not None:
        result.artifacts["setup"] = _setup_record(workspace.setup)
    if workspace.sandbox_kind is not None:  # recorded on the run's row (#184)
        result.artifacts["sandbox_kind"] = workspace.sandbox_kind.value


def _record_repositories(
    result: AgentRunResult, parsed: AgentObjective, workspace: RunWorkspace
) -> None:
    """Record the work in each repository of a run over several (#381).

    The artifacts themselves stay the primary's, as :func:`_record_work` left them.
    """
    entries, change_sets = [], []
    for sub, (target, own) in zip(
        repository_objectives(parsed), workspace.repositories, strict=True
    ):
        work = result.model_copy(update={"artifacts": {}, "repo_change_sets": []})
        _record_work(work, sub, own)
        ahead = _commits_ahead(Path(str(sub.context["repo_path"])), target.base_branch, own.branch)
        entries.append(
            {
                **work.artifacts,
                "repo": target.repo,
                "role": target.role,
                "base_branch": target.base_branch,
                "worktree_path": str(own.path),
                # Against the base branch: a revision may add nothing to its branch.
                "changed": ahead > 0,
            }
        )
        change_sets += work.repo_change_sets
    result.artifacts[REPOSITORIES_KEY] = entries
    result.repo_change_sets = change_sets


def _setup_record(setup: CheckRun) -> dict[str, Any]:
    """What a run keeps of its policy's setup (#693)."""
    return {
        "exit_code": setup.exit_code,
        "timed_out": setup.timed_out,
        "duration_ms": setup.duration_ms,
        "output_tail": SecretRedactor().redact(_default_redactor()(setup.output_tail)),
    }


def _keep_step(run: PreparedRun, step: Step) -> None:
    run.steps.append(step)
    if run.events is not None:
        run.events.on_step(step)


#: The message of the commit that keeps an unfinished run's uncommitted work (#648).
WIP_COMMIT_MESSAGE = "WIP: work left uncommitted when the run ended {how}"


def keep_unfinished_work(workspace: RunWorkspace | None, how: str) -> str | None:
    """Commit what a run that did not succeed left uncommitted to its branch (#648).

    The worktree is removed with the run but the branch stays, and only a succeeded
    run's branch is delivered, so this keeps the work for the person who picks the run
    up. It goes through the run's own ``git_commit`` tool, whose git calls name the
    checkout's recorded git dir (#631). Returns the commit, or ``None`` when nothing
    was left or the commit failed: keeping the work never changes the run's outcome.
    """
    commit = workspace.tools.get("git_commit") if workspace is not None else None
    if commit is None:
        return None
    try:
        kept = commit.run({"message": WIP_COMMIT_MESSAGE.format(how=how)})
    except Exception:
        logger.exception("could not commit an unfinished run's work")
        return None
    return str(kept.data["sha"]) if kept.ok else None


def _run_cost_scope(
    objective: AgentObjective,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    sessions: Callable[[], Session] | None = None,
) -> RunCostScope:
    """The ledger keys of a persisted run's model calls, through the process meter (#467)."""
    task = None
    if objective.task_id is not None:
        with (sessions or create_session_factory())() as session:
            task = session.get(Task, objective.task_id)
    return RunCostScope(
        process_usage_meter(),
        workspace_id=workspace_id,
        agent_run_id=run_id,
        # Keys only a row that exists: the ledger's foreign keys refuse any other.
        task_id=task.id if task is not None else None,
        project_id=task.project_id if task is not None else None,
    )


def close_out_run(
    run: PreparedRun, result: AgentRunResult, *, deliver: bool = True, reuse_existing: bool = False
) -> None:
    """After the loop, in the worker: delivery, risk, terminal events, outcome, write-back.

    ``reuse_existing`` delivers to a pull request already open for the branch, for a
    close-out that may be a retry.
    """
    if deliver:  # a workflow run (deliver=False) is judged by its own gates
        with _closed_out_on_failure(run):  # checks that outlast the run's time limit too (#693)
            _prove_criteria_on_candidate(run, result)
            _escalate_unproven_work(run.objective, result)
            _check_claimed_criteria(run, result)
        note_unchecked_change(result)
    branch = result.artifacts.get("branch")
    if deliver and branch and result.status == RunStatus.SUCCEEDED:
        with _closed_out_on_failure(run):
            _finalize(
                run.objective,
                result,
                branch=str(branch),
                run_id=run.run_id,
                reuse_existing=reuse_existing,
            )
    if run.persisted_row:  # best effort: never alters the run (#193)
        for objective, work in repository_results(run.objective, result):
            classify_change(
                objective,
                work,
                run_id=run.run_id,
                workspace_id=run.workspace_id,
                sessions=create_session_factory,
                redact=_default_redactor(),
            )
    _record_terminal(
        run.objective,
        run.run_id,
        run.workspace_id,
        result,
        events=run.events,
        persisted_row=run.persisted_row,
    )


def _escalate_unproven_work(objective: AgentObjective, result: AgentRunResult) -> None:
    """A task run with acceptance criteria that changed nothing or proved none did
    not do the work: escalate it instead of reporting success (#434).

    A run with no criteria (a question, an investigation) is left as it is.
    """
    if result.status != RunStatus.SUCCEEDED or not objective.acceptance_criteria:
        return
    no_diff = result.artifacts.get("head_commit") == result.artifacts.get("base_commit")
    if objective.primary_repo_target is not None and no_diff:
        reason = "no changes: the run made no commit to its repository"
    elif not result.acceptance_criteria_satisfied:
        reason = "no acceptance criterion proven"
    else:
        return
    _escalate(result, reason)


def _escalate(result: AgentRunResult, reason: str) -> None:
    result.status = RunStatus.ESCALATED
    result.needs_human = True
    result.error = reason
    if result.stop_reason is None:
        result.stop_reason, result.stop_detail = RunStopReason.UNPROVEN, reason


def _prove_criteria_on_candidate(run: PreparedRun, result: AgentRunResult) -> None:
    """Prove a development-path run's criteria with the repository's declared tests (#444).

    No workflow gate runs on this path, so close-out runs #384's proof itself: each
    criterion's mapped tests, run with the ``tests_command`` the run's policy declares
    in the run's sandbox, must fail on the base and pass on the candidate. Each result
    is recorded in ``artifacts["criteria"]``, and the proven ids replace the agent's own
    claim. Any unproven criterion, or no ``tests_command`` to prove one with, escalates
    the run as #434 does, unless the policy declares checks: those then judge the
    agent's claim (#527). A run that changed nothing is left to #434's check.
    """
    objective = run.objective
    base, head = result.artifacts.get("base_commit"), result.artifacts.get("head_commit")
    repo_path = objective.context.get("repo_path")
    if (
        result.status != RunStatus.SUCCEEDED
        or not objective.acceptance_criteria
        or not (repo_path and base and head)
        or head == base
    ):
        return
    repo, base, head = Path(str(repo_path)), str(base), str(head)
    try:
        policy = policy_at(repo, policy_ref(objective, result.artifacts))
    except (ValueError, yaml.YAMLError):
        policy = None  # an unreadable policy declares nothing
    if policy is None or not policy.tests_command:
        if policy is None or not policy.commands:  # else #527's declared checks judge the claim
            _escalate(
                result, f"{NO_TESTS_COMMAND}: the repository's policy declares no tests_command"
            )
        return
    hooks = changed_test_hooks(repo, base, head, [policy.tests_command])
    if hooks:  # a hook could make any mapped test pass or fail
        _escalate(result, f"could_not_verify: the change touches test hooks: {', '.join(hooks)}")
        return
    proofs = prove_criteria(
        repo,
        base=base,
        head=head,
        criteria=[c.id for c in objective.acceptance_criteria],
        proof_map=result.artifacts.get("criterion_proof"),
        policy=policy,
        passed_checks=(),  # this path runs no declared check, so a `check` entry is unproven
        run_id=run.run_id,
        workspace_id=run.workspace_id,
    )
    result.artifacts[CRITERIA_KEY] = [asdict(p) for p in proofs]
    result.acceptance_criteria_satisfied = [p.id for p in proofs if p.verdict == PROVEN]
    if len(result.acceptance_criteria_satisfied) < len(proofs):
        _escalate(result, proof_summary(proofs))


#: What an ungoverned run's result says when no declared check judged its change (#928).
CHECKS_NOT_RUN = (
    "The repository's declared checks (`commands` in .scf/policy.yaml) were not run on this "
    "change. This run had no workflow run, and outside one they run only to judge the "
    "acceptance criteria the agent claims. The governed path (WORKFLOW_ENGINE_BACKEND=temporal) "
    "runs them on every change."
)


def note_unchecked_change(result: AgentRunResult) -> None:
    """Say on the result that no declared check ran, so a success never reads as verified."""
    head = result.artifacts.get("head_commit")
    changed = head is not None and head != result.artifacts.get("base_commit")
    if not changed or "declared_checks" in result.artifacts:
        return
    result.artifacts["checks_not_run"] = CHECKS_NOT_RUN
    result.summary = f"{result.summary}\n\n{CHECKS_NOT_RUN}" if result.summary else CHECKS_NOT_RUN


def _check_claimed_criteria(run: PreparedRun, result: AgentRunResult) -> None:
    """Prove the agent's claimed criteria with the declared checks, or say they are only claimed.

    With no workflow run nothing else checks the work, so the criteria the agent
    reports met are its own claim (#527). The repository's declared checks run on
    the head commit: when every one passes the claimed criteria are recorded as
    proven, a failing one escalates the run, and with none declared (or none run)
    they stay claimed. ``artifacts["criteria"]`` and the summary say which. Criteria
    the declared tests already proved one by one (#444) keep that record; a failing
    declared check still escalates the run.
    """
    claimed = list(result.acceptance_criteria_satisfied)
    if not claimed:
        return
    tested = isinstance(result.artifacts.get(CRITERIA_KEY), list)
    repo_path = run.objective.context.get("repo_path")
    head = result.artifacts.get("head_commit")
    runs = []
    if result.status == RunStatus.SUCCEEDED and repo_path and head:
        mirror, target = Path(str(repo_path)), run.objective.primary_repo_target
        try:
            policy = policy_at(mirror, policy_ref(run.objective, result.artifacts))
        except (ValueError, yaml.YAMLError):
            policy = None  # an unreadable policy declares no command
        runs = run_declared_checks(
            mirror,
            str(head),
            policy,
            base=target.base_branch if target else result.artifacts.get("base_commit"),
            run_id=run.run_id,
            workspace_id=run.workspace_id,
        )
    failed = [r.id for r in runs if not r.passed]
    if runs:
        result.artifacts["declared_checks"] = {r.id: r.outcome for r in runs}
    if not tested:
        proven = claimed if runs and not failed else []
        result.acceptance_criteria_satisfied = proven  # only proven criteria are satisfied (#568)
        result.artifacts["criteria"] = {
            "proven": proven,
            "claimed": [c for c in claimed if c not in proven],
        }
        if proven:
            checks = ", ".join(r.id for r in runs)
            note = (
                f"Acceptance criteria proven by the declared checks ({checks} passed on the head): "
                f"{', '.join(proven)}."
            )
        else:
            why = (
                f"declared checks failed: {', '.join(failed)}"
                if failed
                else "no declared check ran to prove them"
            )
            note = f"Acceptance criteria only claimed by the agent, not proven ({why}): "
            note += f"{', '.join(claimed)}."
        result.summary = f"{result.summary}\n\n{note}" if result.summary else note
    if failed:
        _escalate(result, f"declared checks failed: {', '.join(failed)}")


def failure_result(
    run_id: uuid.UUID,
    task_id: uuid.UUID | None,
    exc: BaseException,
    *,
    steps: list[Step] | None = None,
    time_limit: tuple[float, str] | None = None,
) -> AgentRunResult:
    """The result a failure leaves: Celery's soft time limit escalates, anything else fails.

    A provider that refuses for want of credit leaves ``model_credit_exhausted`` (#393).
    The result keeps the ``steps`` made before the failure. An escalation names how
    long the run had and the setting that raises it (#635): ``time_limit``, else the
    limit of the Celery task it ran in.
    """
    from celery.exceptions import SoftTimeLimitExceeded

    if isinstance(exc, SoftTimeLimitExceeded):
        seconds, setting = time_limit or _task_soft_time_limit()
        error = (
            f"soft_time_limit_exceeded: the run had {seconds:g} s; raise {setting}"
            " to give it longer"
        )
        return AgentRunResult(
            run_id=run_id,
            task_id=task_id,
            status=RunStatus.ESCALATED,
            steps=steps or [],
            error=error,
            stop_reason=RunStopReason.TIME_LIMIT,
            stop_detail=error,
        )
    error = (
        exc.reason
        if isinstance(exc, ModelCreditExhausted | SetupFailed | ToolchainMissing)
        else _error_text(exc)
    )
    stop = RunStopReason.ERROR
    if isinstance(exc, ModelCreditExhausted):
        stop = RunStopReason.PROVIDER_FAILURE
    elif isinstance(exc, ToolchainMissing):
        stop = RunStopReason.MISSING_TOOL
    return AgentRunResult(
        run_id=run_id,
        task_id=task_id,
        status=RunStatus.FAILED,
        steps=steps or [],
        error=error,
        artifacts={"setup": _setup_record(exc.run)} if isinstance(exc, SetupFailed) else {},
        stop_reason=stop,
        stop_detail=error,
    )


def _task_soft_time_limit() -> tuple[float, str]:
    """The soft limit of the Celery task running now and the setting that raises it."""
    from celery import current_task

    if getattr(current_task, "name", None) == run_agent_task.name:
        return RELIABILITY.agent_run_soft_time_limit, AGENT_RUN_SOFT_TIME_LIMIT_ENV
    return RELIABILITY.task_soft_time_limit, "SCF_TASK_SOFT_TIME_LIMIT"


def _error_text(exc: BaseException) -> str:
    """The class name and a redacted, bounded message, so a run says why it failed (#529)."""
    message = str(exc).strip()
    if not message:
        return type(exc).__name__
    # Both redactors, as on delivery: the shared one knows no PEM block (#186).
    text = SecretRedactor().redact(_default_redactor()(f"{type(exc).__name__}: {message}"))
    return text if len(text) <= _ERROR_TEXT_CAP else text[: _ERROR_TEXT_CAP - 1] + "…"


@contextmanager
def _closed_out_on_failure(run: PreparedRun) -> Iterator[None]:
    """Close the run out on a failure, then re-raise so the caller's own semantics apply.

    A runaway loop that trips the soft time limit is recorded ESCALATED, so the run
    does not stay PENDING and block its issue or cap slot; the caller turns it into
    its marker.
    """
    try:
        yield
    except Exception as exc:
        _record_terminal(
            run.objective,
            run.run_id,
            run.workspace_id,
            failure_result(run.run_id, run.objective.task_id, exc, steps=run.steps),
            events=run.events,
            persisted_row=run.persisted_row,
        )
        raise


def _record_terminal(
    objective: AgentObjective,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    result: AgentRunResult,
    *,
    events: RunRecord | None,
    persisted_row: bool,
) -> None:
    """Close a run out: terminal events, outcome, then tracker write-back.

    Terminal events first: a stream that sees the run's final status may
    stop, so its last events must already be stored. Best-effort on the
    failure paths: a recording error must never mask the original exception
    or marker (the sinks themselves already swallow their own errors).

    A run with no workflow run passed no gate, and its record says so (#277).
    """
    if objective.context.get("workflow_run_id") is None:
        result.artifacts["governance"] = "none"
    _explain_stop(objective, result)
    _emit_terminal(events, result)
    if persisted_row:
        _record_run_outcome(run_id, workspace_id, result)
        _maybe_tracker_writeback(objective, run_id, workspace_id, result)


#: The stop reasons of a run whose model ended it by finishing.
_MODEL_FINISHED = frozenset(
    {
        RunStopReason.CONFIDENCE_GATE,
        RunStopReason.POLICY_DENIED,
        RunStopReason.TOOL_FAILED,
        RunStopReason.UNPROVEN,
    }
)


def _explain_stop(objective: AgentObjective, result: AgentRunResult) -> None:
    """Say why the run stopped short, and name each criterion it left unmet with why (#639)."""
    if result.stop_reason is None and result.status is not RunStatus.SUCCEEDED:
        result.stop_reason, result.stop_detail = RunStopReason.ERROR, result.error
    why = result.stop_detail or result.error or "the run did not claim it"
    if result.stop_reason in _MODEL_FINISHED:
        why = f"The model finished the run without claiming it. {why}"
    proofs = result.artifacts.get(CRITERIA_KEY)
    unproven: dict[str, str] = {}
    if isinstance(proofs, list):  # each criterion's own tests (#444)
        unproven = {
            str(p.get("id")): f"not proven by its tests: {p.get('reason') or p.get('verdict')}"
            for p in proofs
            if isinstance(p, dict)
        }
    elif isinstance(proofs, dict):  # the declared checks (#527)
        claimed = [str(c) for c in proofs.get("claimed") or ()]
        unproven = dict.fromkeys(claimed, "claimed by the agent, but no check proved it")
    met = result.acceptance_criteria_satisfied
    result.unmet_criteria = [
        UnmetCriterion(id=ac.id, text=ac.text, reason=unproven.get(ac.id, why))
        for ac in objective.acceptance_criteria
        if ac.id not in met
    ]


def _mark_started(run_id: uuid.UUID, workspace_id: uuid.UUID) -> None:
    """Mark the run running, and stamp when, as a worker picks it up (best effort)."""
    try:
        with create_session_factory()() as session:
            row = session.get(AgentRun, run_id, with_for_update=True)
            if row is None or row.workspace_id != workspace_id:
                return
            if row.status is DbRunStatus.PENDING:  # never reopens a run that ended
                row.status = DbRunStatus.RUNNING
            if row.started_at is None:
                row.started_at = datetime.now(UTC)
                agent_run_started(session, row)
            session.commit()
    except Exception:
        logger.exception("could not mark agent run %s started", run_id)


def _event_sink(run_id: uuid.UUID, workspace_id: uuid.UUID) -> RunRecord:
    return InProcessRunRecord(
        run_id,
        workspace_id,
        session_factory=create_session_factory(),
        redact=_default_redactor(),
    )


def record_model_events(client: ModelClient, events: RunRecord, *, role: str) -> None:
    """Put ``client``'s waits and its fallback (#944) in the run's events, as ``role``'s."""
    if not isinstance(client, ResilientModelClient):
        return

    def on_event(event: dict[str, Any]) -> None:
        events.emit(
            RunEventDraft(
                type=RunEventType.AGENT_MESSAGE,
                summary=f"{role}: {event['text']}",
                payload={**event, "role": role},
            )
        )

    client.on_event = on_event


def _emit_terminal(events: RunRecord | None, result: AgentRunResult) -> None:
    from celery.exceptions import SoftTimeLimitExceeded

    if events is None:
        return
    try:
        for draft in terminal_drafts(result):
            events.emit(draft)
    except SoftTimeLimitExceeded:  # the run is over: what is left is to record its outcome
        logger.warning("the time limit was reached as the run's last events were recorded")


def _record_run_outcome(
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    result: AgentRunResult,
    *,
    session_factory: Callable[[], Session] | None = None,
) -> None:
    """Write a run's terminal state onto the ``agent_run`` row the API created.

    Scoped to the row's own workspace, so a forged id from another tenant is a no-op.
    The write is retried (#514); a final failure is logged, not raised: the result is
    still returned to the broker, and the stale-run sweeper fails the run later.
    """
    for attempt in range(1, OUTCOME_WRITE_ATTEMPTS + 1):
        try:
            _write_run_outcome(run_id, workspace_id, result, session_factory)
            return
        except Exception:
            if attempt == OUTCOME_WRITE_ATTEMPTS:
                logger.exception(
                    "failed to record the outcome of agent run %s after %d attempts",
                    run_id,
                    attempt,
                )
                return
            logger.warning("retrying the outcome write of agent run %s", run_id, exc_info=True)
            time.sleep(OUTCOME_RETRY_DELAY_S * attempt)


def _write_run_outcome(
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    result: AgentRunResult,
    session_factory: Callable[[], Session] | None,
) -> None:
    factory = session_factory or create_session_factory()
    with factory() as session:
        row = session.get(AgentRun, run_id, with_for_update=True)
        if row is None or row.workspace_id != workspace_id:
            return
        if row.context_refs:
            # The bundle's refs travel with the recorded outcome (spec J §2.5).
            result.artifacts["context_refs"] = list(row.context_refs)
        row.status = DbRunStatus(result.status.value)
        if result.steps:  # a result made without the loop's keeps the steps already saved (#636)
            row.steps = [step.model_dump(mode="json") for step in result.steps]
        # Preserve the write-back and executor claims: replacing output wholesale
        # would erase their at-most-once guards on a redelivery.
        previous = row.output or {}
        row.output = result.model_dump(mode="json") | {
            key: previous[key] for key in ("tracker_writeback", EXECUTOR_KEY) if previous.get(key)
        }
        ran = (result.artifacts.get("model_usage") or {}).get("model") or ""
        if ran.startswith("local-cli"):  # the CLI that answered; the row has the setting's label
            row.model = ran
        row.confidence = result.confidence
        # The tier the run's commands ran in (#184); an unknown value never fails the record.
        sandbox_kind = result.artifacts.get("sandbox_kind")
        if isinstance(sandbox_kind, str) and sandbox_kind in DbSandboxKind.__members__.values():
            row.sandbox_kind = DbSandboxKind(sandbox_kind)
        if row.completed_at is None:
            agent_run_ended(session, row)
        row.completed_at = datetime.now(UTC)
        session.commit()


def _maybe_tracker_writeback(
    objective: AgentObjective,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    result: AgentRunResult,
    *,
    session_factory: Any = None,
    connections: Any = None,
) -> None:
    """Spec M M2: one run-state comment to the originating tracker issue.

    Runs after :func:`_record_run_outcome` for every terminal state. Only a
    forge-set ``context["tracker"]`` block (stripped from callers at run
    creation) triggers it. Best-effort by construction —
    :func:`scf_worker.tasks.pm_dispatch.post_run_writeback` never raises,
    and this wrapper swallows even seam failures so a tracker outage can
    never change a run's recorded outcome.
    """
    tracker = objective.context.get("tracker")
    if not isinstance(tracker, dict) or not tracker.get("connection_id"):
        return
    try:
        from scf_worker.tasks.pm_dispatch import free_slot, pause_dispatch, post_run_writeback

        factory = session_factory or create_session_factory()
        service = connections
        if service is None:  # pragma: no cover - prod seam
            from scf_worker.tasks.pm_dispatch import _connection_service

            service = _connection_service(factory)
        if result.error == ModelCreditExhausted.reason:
            # The account is spent: stop starting issues before this one frees its slot.
            pause_dispatch(factory, workspace_id, run_id=run_id)
        outcome = post_run_writeback(
            factory,
            run_id=run_id,
            workspace_id=workspace_id,
            result=result,
            tracker=tracker,
            connections=service,
        )
        # The run's slot is free: start the connection's next queued issue (#386),
        # once per run (a redelivered outcome finds its write-back recorded).
        if outcome != "already_recorded":
            free_slot(factory, tracker, service)
    except Exception:
        logger.exception("tracker write-back seam failed for run %s (non-fatal)", run_id)


def _commits_ahead(repo_path: Path, base: str, branch: str) -> int:
    out = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "rev-list", "--count", f"{base}..{branch}"],
        cwd=repo_path,
        check=True,
        capture_output=True,
        text=True,
    )
    return int(out.stdout.strip() or 0)


def _finalize(
    objective: AgentObjective,
    result: AgentRunResult,
    *,
    branch: str,
    run_id: uuid.UUID,
    reuse_existing: bool = False,
) -> None:
    """Open the run's PR when the objective names a GitHub repository (spec G §4).

    Records the outcome in ``result.artifacts["pull_request"]``: ``opened`` with
    the PR, ``no_changes``, ``not_configured`` (the workspace has no GitHub App
    credentials, #186), or a failure that fails the run — delivery that did not
    happen is not success. A target with ``delivery: branch`` (#638) pushes the
    branch and opens no PR: ``result.artifacts["delivery"]`` names the branch, its
    commit and ``pushed``, ``not_configured`` or ``failed``.
    """
    from scf_api.services.agent_dispatch import ungoverned_runs_allowed
    from scf_api.services.repairs import RepairProposal
    from scf_api.services.workflow_engine import resolve_backend

    repo_full_name = objective.context.get("repo_full_name")
    if not repo_full_name:
        return
    if resolve_backend() == "temporal" or not ungoverned_runs_allowed():
        # This run has no workflow run. With the durable engine selected, only a
        # workflow run delivers (FR-007); without it, only development may (#277).
        result.artifacts["pull_request"] = {"status": "ungoverned_refused"}
        return
    repo_path = Path(str(objective.context["repo_path"]))
    target = objective.primary_repo_target
    base = target.base_branch if target else "main"
    if _commits_ahead(repo_path, base, branch) == 0:
        result.artifacts["pull_request"] = {"status": "no_changes"}
        return
    workspace_id = uuid.UUID(str(objective.context["workspace_id"]))
    credentials = workspace_credentials(workspace_id, str(repo_full_name))
    if target is not None and target.delivery == "branch":
        delivery: dict[str, Any] = {
            "mode": "branch",
            "branch": branch,
            "commit": result.artifacts.get("head_commit"),
            "status": "not_configured" if credentials is None else "pushed",
        }
        result.artifacts["delivery"] = delivery
        if credentials is None:
            return
        try:
            push_branch(
                repo_path=repo_path,
                branch=branch,
                repo_full_name=str(repo_full_name),
                workspace_id=workspace_id,
                credentials=credentials,
                run_id=run_id,
            )
        except Exception as exc:  # the branch was not delivered
            message = SecretRedactor().redact(_default_redactor()(f"{type(exc).__name__}: {exc}"))
            result.status = RunStatus.FAILED
            result.error = f"run branch could not be pushed: {message}"
            delivery.update(status="failed", error=message)
        return
    if credentials is None:
        result.artifacts["pull_request"] = {"status": "not_configured"}
        return
    title = f"{objective.key + ': ' if objective.key else ''}{objective.objective}"[:120]
    body = (
        f"Opened by SCF agent run `{run_id}`.\n\n{result.summary or result.output or ''}\n\n"
        "**Ungoverned run:** this change was made with no workflow run, so it passed "
        "no spec or plan gate and carries no attestation. SCF allows that only in a "
        "development environment.\n\n"
        "Merging requires human approval through the SCF `pr` gate."
    )
    if runner := result.artifacts.get("executed_by"):  # set by SCF from the lease (#261)
        body = (
            f"**Executed by an external runner:** `{runner}` made this change on a machine SCF "
            f"does not control. SCF imported its commits and opened this pull request.\n\n{body}"
        )
    if repair := (objective.context.get("intake") or {}).get("repair"):
        body = f"{RepairProposal.model_validate(repair).pr_line}\n\n{body}"
    try:
        pr = push_and_open_pr(
            repo_path=repo_path,
            branch=branch,
            repo_full_name=str(repo_full_name),
            base_branch=base,
            title=title,
            body=body,
            credentials=credentials,
            workspace_id=workspace_id,
            run_id=run_id,
            reuse_existing=reuse_existing,
        )
    except Exception as exc:  # push or API failure: the change was not delivered
        # The shared redactor knows no PEM block; the canonical one does (#186).
        message = SecretRedactor().redact(_default_redactor()(f"{type(exc).__name__}: {exc}"))
        result.status = RunStatus.FAILED
        result.error = f"pull request could not be opened: {message}"
        result.artifacts["pull_request"] = {"status": "failed", "error": message}
        return
    result.artifacts["pull_request"] = {"status": "opened", "number": pr.number, "url": pr.url}
