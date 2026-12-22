"""Celery application for the SCF worker (indexer, syncer, agent-runner).

The :class:`~celery.Celery` instance is created at import time but does **not**
open a broker connection until a worker starts or a task is dispatched, so
importing this module stays hermetic (tests register/inspect tasks without a live
Redis). Broker/result-backend URLs come from ``SCF_REDIS_URL`` (with
``SCF_REDIS_PASSWORD`` inserted) to match the rest of the workspace; ``include``
pre-imports the task modules so their ``@celery_app.task`` registrations are present.
"""

from __future__ import annotations

from celery import Celery, Task
from celery.signals import celeryd_init

from scf_api.settings import redis_url_from_env
from scf_contracts.legacy_names import (
    CELERY_QUEUE,
    LEGACY_TASK_PREFIX,
    TASK_PREFIX,
    warn_once,
)


def get_broker_url() -> str:
    """Resolve the Celery broker/result URL from the environment."""
    return redis_url_from_env()


celery_app = Celery(
    "scf",
    broker=get_broker_url(),
    backend=get_broker_url(),
    include=[
        "scf_worker.indexer",
        "scf_worker.syncer",
        "scf_worker.agent_runner",
        "scf_worker.run_export",
        "scf_worker.failed_tasks",
        "scf_worker.readiness",
        "scf_worker.auto_approver",
        "scf_worker.earned_autonomy",
        "scf_worker.launched_runs",
        "scf_worker.run_lessons",
        "scf_worker.benchmark_checks",
        "scf_worker.world_reading",
        "scf_worker.workspace_deletion",
        "scf_worker.world_upkeep",
        "scf_worker.retention",
        "scf_worker.tasks.incident",
        "scf_worker.tasks.sandbox",
        "scf_worker.tasks.knowledge_mcp",
        "scf_worker.tasks.knowledge_refresh",
        "scf_worker.tasks.automations",
        "scf_worker.tasks.integration_queue",
        "scf_worker.tasks.sprint_tasks",
        "scf_worker.tasks.auth",
        "scf_worker.tasks.authz",
        "scf_worker.tasks.approvals",
        "scf_worker.tasks.external_runs",
        "scf_worker.tasks.marketplace",
        "scf_worker.tasks.observability",
        "scf_worker.tasks.sso",
        "scf_worker.tasks.audit",
        "scf_worker.tasks.self_eval_mint",
        "scf_worker.tasks.self_eval_run",
        "scf_worker.tasks.deployments",
        "scf_worker.tasks.pm_sync",
        "scf_worker.tasks.slack_digest",
        "scf_worker.tasks.paging",
        "scf_worker.tasks.triage",
        "scf_worker.beat",
    ],
)
celery_app.conf.task_default_queue = CELERY_QUEUE

#: Task names from before the rename that do not follow ``forge.X`` -> ``scf.X``.
_LEGACY_TASK_NAMES = {
    "forge_worker.tasks.incident.run_incident_diagnosis": (
        "scf_worker.tasks.incident.run_incident_diagnosis"
    ),
}


def legacy_task_names(app: Celery = celery_app) -> dict[str, str]:
    """Each old task name still accepted until 0.2.0, mapped to its task's name now."""
    names = {
        LEGACY_TASK_PREFIX + name.removeprefix(TASK_PREFIX): name
        for name in app.tasks
        if name.startswith(TASK_PREFIX)
    }
    names.update({old: new for old, new in _LEGACY_TASK_NAMES.items() if new in app.tasks})
    return names


def register_legacy_task_names(app: Celery = celery_app) -> list[str]:
    """Register every old task name as an alias of its task; return the names added.

    A message sent before the upgrade (queued in Redis, or by a beat schedule written
    then) names the old task: the alias runs the same task, logging once that the
    old name is deprecated. Idempotent.
    """
    added = []
    for old, new in legacy_task_names(app).items():
        if old in app.tasks:
            continue
        task_cls = type(app.tasks[new])

        def __call__(
            self: Task, *args: object, _old: str = old, _new: str = new, **kwargs: object
        ) -> object:
            warn_once(f"Celery task {_old}", _new)
            return super(type(self), self).__call__(*args, **kwargs)

        alias = type(task_cls.__name__, (task_cls,), {"name": old, "__call__": __call__})
        app.tasks.register(alias())
        added.append(old)
    return added


# HARD-11: apply the env-driven reliability knobs (acks_late + reject-on-lost so
# an interrupted task re-queues, fair prefetch, per-child task cap bounding
# memory, soft/hard time limits for runaway tasks). Default-on with safe
# defaults so dev/test are unaffected; overridden via SCF_* env vars.
from scf_worker.reliability import configure_reliability, fit_visibility_timeout  # noqa: E402

#: The limits applied, which ``forge.agent.run`` takes its own from (#635).
RELIABILITY = configure_reliability(celery_app)


def _fit_visibility_timeout(**_kwargs: object) -> None:
    """Once the worker has imported every task, before it connects to the broker (#635)."""
    fit_visibility_timeout(celery_app)


celeryd_init.connect(_fit_visibility_timeout, weak=False)


# F38 + HARD-10: one shared telemetry init per worker process (env-driven; the
# lean default installs no-op providers and never opens a connection, while
# OBS_ENABLED=true + an OTLP endpoint stands up the real exporters). Delegates
# to the worker observability module (which also owns the process UsageMeter).
def _init_worker_telemetry(**_kwargs: object) -> None:  # pragma: no cover - worker boot
    from scf_worker.observability import setup_worker_telemetry

    setup_worker_telemetry()


try:  # connecting the signal is safe at import; it fires only in real workers
    from celery.signals import worker_process_init

    worker_process_init.connect(_init_worker_telemetry, weak=False)
except Exception:  # pragma: no cover - celery signal API unavailable
    pass


# ADR-0018: a bad embedder config refuses worker startup, not every knowledge
# task. ``worker_init`` fires once in the main worker process (unlike
# ``worker_process_init``, whose failure would respawn pool children in a
# loop). Celery's signal dispatch swallows ``Exception``, so a factory
# refusal is re-raised as ``SystemExit`` — a ``BaseException`` the dispatcher
# cannot swallow — which stops the worker boot. Warming the per-process
# cached embedder here also means a ``local`` model loads once at boot.
def _init_worker_embedder(**_kwargs: object) -> None:
    from scf_api.settings import get_settings
    from scf_knowledge.reranker import check_rerank_provider
    from scf_worker.indexer import get_configured_embedder

    try:
        get_configured_embedder()
        settings = get_settings()
        if settings.rerank_enabled:
            check_rerank_provider(settings.rerank_provider)
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(f"refusing to start worker: {exc}") from exc


# #239: an unknown run executor, or one the sandbox tier or backend cannot serve,
# refuses worker startup the same way.
def _init_run_executor(**_kwargs: object) -> None:
    from scf_worker.run_executor import check_run_executor

    try:
        check_run_executor()
    except ValueError as exc:
        raise SystemExit(f"refusing to start worker: {exc}") from exc


try:  # connecting the signal is safe at import; it fires only in real workers
    from celery.signals import worker_init

    worker_init.connect(_init_worker_embedder, weak=False)
    worker_init.connect(_init_run_executor, weak=False)
    # After the task modules are imported (the loader imports them before worker_init)
    # and before the consumer maps task names to handlers.
    worker_init.connect(lambda **_: register_legacy_task_names(), weak=False)
except Exception:  # pragma: no cover - celery signal API unavailable
    pass

__all__ = ["celery_app", "get_broker_url", "legacy_task_names", "register_legacy_task_names"]
