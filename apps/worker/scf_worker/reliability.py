"""Worker reliability primitives (HARD-11).

Extends the existing Celery worker with the operational guarantees a self-hosted
operator needs to run SCF without losing or duplicating work:

* :class:`TransientError` — a marker exception for *retryable* failures (a DB /
  Redis / network blip). Deterministic failures raise their own exception type
  and surface immediately instead of burning the retry budget.
* :class:`ScfTask` — a shared Celery task base that turns on ``acks_late`` (a
  task interrupted by SIGTERM / OOM is re-queued, not dropped), auto-retries
  :class:`TransientError` with exponential backoff + jitter, and exposes an
  idempotency guard (:meth:`ScfTask.is_duplicate`) so a *re-delivered* message
  is a no-op rather than a double-run. ``acks_late`` is only safe paired with
  this dedup, so they ship together. While the task runs its claim is a lease, so a
  message delivered again because its worker died is not dropped (#806).
* :func:`configure_reliability` — applies the fair-dispatch / memory-bound /
  runaway-task Celery knobs, all env-driven so dev/test stay untouched.

Everything is default-on but degrades cleanly: the dedup guard falls back to an
in-process store when no Redis is reachable, so the unit suite needs no broker.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import celery
from celery.signals import task_postrun
from celery.states import RETRY

from scf_api.enqueue import RETRY_HEADER
from scf_contracts import env as scf_env
from scf_contracts.env import getenv

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "AGENT_RUN_SOFT_TIME_LIMIT_ENV",
    "LOCAL_CLI_AGENT_RUN_SOFT_TIME_LIMIT",
    "REDIS_VISIBILITY_TIMEOUT",
    "DedupBackend",
    "InMemoryDedupBackend",
    "RedisDedupBackend",
    "ScfTask",
    "TransientError",
    "WorkerReliabilitySettings",
    "configure_reliability",
    "fit_visibility_timeout",
    "resolve_dedup_backend",
]


logger = logging.getLogger(__name__)

#: The agent run task's own soft limit (#635); an escalation names it.
AGENT_RUN_SOFT_TIME_LIMIT_ENV = "SCF_AGENT_RUN_SOFT_TIME_LIMIT"
#: The agent run's default soft limit with the local-CLI provider: one call takes about
#: a minute there, so the 300 s every other task gets fits only a handful (#635).
LOCAL_CLI_AGENT_RUN_SOFT_TIME_LIMIT = 3000
#: Redis redelivers an unacknowledged message after this long (kombu's default). With
#: ``acks_late`` a task still running past it would be redelivered, so it is raised to
#: stay above every hard limit set here.
REDIS_VISIBILITY_TIMEOUT = 3600


class TransientError(Exception):
    """A retryable failure (transient DB / Redis / network blip).

    Tasks that raise this are auto-retried by :class:`ScfTask` with backoff;
    every other exception is treated as deterministic and surfaces at once.
    """


def _env_int(name: str, default: int) -> int:
    raw = scf_env.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = scf_env.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class WorkerReliabilitySettings:
    """Env-driven Celery reliability knobs (``SCF_``-prefixed, safe defaults)."""

    prefetch_multiplier: int = 1
    max_tasks_per_child: int = 200
    task_soft_time_limit: int = 300
    task_time_limit: int = 360
    #: ``forge.agent.run``'s own limits: by default the task limits above, or
    #: :data:`LOCAL_CLI_AGENT_RUN_SOFT_TIME_LIMIT` with the local-CLI provider.
    agent_run_soft_time_limit: int = 300
    agent_run_time_limit: int = 360
    max_retries: int = 3
    retry_backoff: bool = True
    acks_late: bool = True
    reject_on_worker_lost: bool = True

    @classmethod
    def from_env(cls) -> WorkerReliabilitySettings:
        """Resolve the reliability settings from the process environment."""
        from scf_agent.providers.config import ModelClientConfig, ProviderName

        soft = _env_int("SCF_TASK_SOFT_TIME_LIMIT", 300)
        hard = _env_int("SCF_TASK_TIME_LIMIT", 360)
        model = ModelClientConfig.from_env()  # the provider the worker's runs will use
        local_cli = model is not None and model.provider is ProviderName.local_cli
        run_default = LOCAL_CLI_AGENT_RUN_SOFT_TIME_LIMIT if local_cli else soft
        run_soft = _env_int(AGENT_RUN_SOFT_TIME_LIMIT_ENV, run_default)
        if model is not None and model.timeout_s >= run_soft:
            logger.warning(
                "one model call may take %.0f s, as long as the agent run's whole soft time "
                "limit of %d s; raise %s",
                model.timeout_s,
                run_soft,
                AGENT_RUN_SOFT_TIME_LIMIT_ENV,
            )
        return cls(
            prefetch_multiplier=_env_int("SCF_WORKER_PREFETCH_MULTIPLIER", 1),
            max_tasks_per_child=_env_int("SCF_WORKER_MAX_TASKS_PER_CHILD", 200),
            task_soft_time_limit=soft,
            task_time_limit=hard,
            agent_run_soft_time_limit=run_soft,
            # A minute past the soft limit, so the run can record its escalation.
            agent_run_time_limit=_env_int("SCF_AGENT_RUN_TIME_LIMIT", run_soft + 60),
            max_retries=_env_int("SCF_TASK_MAX_RETRIES", 3),
            retry_backoff=_env_bool("SCF_TASK_RETRY_BACKOFF", True),
            acks_late=_env_bool("SCF_TASK_ACKS_LATE", True),
            reject_on_worker_lost=_env_bool("SCF_TASK_REJECT_ON_WORKER_LOST", True),
        )


class DedupBackend(Protocol):
    """A SETNX-style dedup store keyed by an idempotency token."""

    def seen(self, key: str, *, ttl_s: int) -> bool:
        """Register ``key``; return ``True`` iff it was *already* present.

        The first caller for a key gets ``False`` (claimed the slot); every
        re-delivery inside the TTL gets ``True`` (duplicate — skip the work).
        """

    def hold(self, key: str, *, ttl_s: int) -> None:
        """Keep ``key`` for ``ttl_s`` from now."""

    def release(self, key: str) -> None:
        """Forget ``key``."""


class InMemoryDedupBackend:
    """Process-local dedup store (dev/test; no Redis).

    Thread-safe and TTL-aware so a re-enqueue after the window elapses is not a
    false duplicate. Not shared across worker processes — production uses
    :class:`RedisDedupBackend`; this keeps the unit suite broker-free.
    """

    def __init__(self) -> None:
        self._seen: dict[str, float] = {}  # key -> expiry monotonic ts
        self._lock = threading.Lock()

    def seen(self, key: str, *, ttl_s: int) -> bool:
        now = time.monotonic()
        with self._lock:
            self._evict(now)
            if key in self._seen:
                return True
            self._seen[key] = now + max(1, ttl_s)
            return False

    def hold(self, key: str, *, ttl_s: int) -> None:
        with self._lock:
            self._seen[key] = time.monotonic() + max(1, ttl_s)

    def release(self, key: str) -> None:
        with self._lock:
            self._seen.pop(key, None)

    def _evict(self, now: float) -> None:
        expired = [k for k, exp in self._seen.items() if exp <= now]
        for k in expired:
            del self._seen[k]


class RedisDedupBackend:
    """Redis-backed dedup: ``SET key 1 NX EX ttl`` collapses re-deliveries."""

    def __init__(self, client: object) -> None:
        self._client = client

    def seen(self, key: str, *, ttl_s: int) -> bool:
        # redis-py returns True when the key was set (i.e. first sight), None
        # when NX failed (already present). Invert to "already seen".
        claimed = self._client.set(  # type: ignore[attr-defined]
            key, "1", nx=True, ex=max(1, ttl_s)
        )
        return not bool(claimed)

    def hold(self, key: str, *, ttl_s: int) -> None:
        self._client.set(key, "1", ex=max(1, ttl_s))  # type: ignore[attr-defined]

    def release(self, key: str) -> None:
        self._client.delete(key)  # type: ignore[attr-defined]


_DEDUP_LOCK = threading.Lock()
_DEDUP_BACKEND: DedupBackend | None = None


def resolve_dedup_backend() -> DedupBackend:
    """Return the process-wide dedup backend (Redis when reachable, else memory).

    Resolved once and cached. A Redis outage or a missing client degrades to the
    in-process backend rather than failing the task — dedup is a best-effort
    guard layered on top of the tasks' own content-hash idempotency.
    """
    global _DEDUP_BACKEND
    with _DEDUP_LOCK:
        if _DEDUP_BACKEND is not None:
            return _DEDUP_BACKEND
        _DEDUP_BACKEND = _build_dedup_backend()
        return _DEDUP_BACKEND


def set_dedup_backend(backend: DedupBackend | None) -> None:
    """Override the cached dedup backend (test seam)."""
    global _DEDUP_BACKEND
    with _DEDUP_LOCK:
        _DEDUP_BACKEND = backend


def _build_dedup_backend() -> DedupBackend:
    backend = getenv("SCF_TASK_DEDUP_BACKEND", "").strip().lower()
    if backend == "memory":
        return InMemoryDedupBackend()
    try:
        import redis

        from scf_api.settings import redis_url_from_env

        url = redis_url_from_env()
        client = redis.Redis.from_url(url)
        return RedisDedupBackend(client)
    except Exception:
        # No redis client installed / unreachable — degrade to in-process.
        return InMemoryDedupBackend()


_DEDUP_TTL_S = _env_int("SCF_TASK_DEDUP_TTL_SECONDS", 86_400)
#: How long a running task's claim outlives its worker; renewed while the task runs.
_LEASE_S = 60


class _Lease:
    """A running task's dedup claim, renewed until the task ends or its process dies (#806)."""

    def __init__(self, backend: DedupBackend, key: str, *, ttl_s: int) -> None:
        self._backend, self._key, self._ttl_s = backend, key, ttl_s
        self._ended = threading.Event()
        self._thread = threading.Thread(target=self._renew, daemon=True)
        self._thread.start()

    def _renew(self) -> None:
        while not self._ended.wait(_LEASE_S / 3):
            try:
                self._backend.hold(self._key, ttl_s=_LEASE_S)
            except Exception:
                logger.warning("could not renew the claim %s", self._key, exc_info=True)

    def end(self, *, retrying: bool) -> None:
        """Free the key for the task's own retry, else keep it: an ended task never re-runs."""
        self._ended.set()
        self._thread.join()
        if retrying:
            self._backend.release(self._key)
        else:
            self._backend.hold(self._key, ttl_s=self._ttl_s)


@task_postrun.connect(weak=False)
def _end_lease(task: celery.Task, state: str, **_kwargs: object) -> None:
    lease = getattr(task.request, "dedup_lease", None)
    if lease is not None:
        lease.end(retrying=state == RETRY)


class ScfTask(celery.Task):
    """Shared reliability base for every SCF Celery task.

    ``acks_late`` re-queues a task interrupted mid-flight; :class:`TransientError`
    is auto-retried with exponential backoff + jitter; :meth:`is_duplicate`
    guards against a re-delivered message re-running non-idempotently.
    """

    autoretry_for = (TransientError,)
    retry_backoff = True
    retry_jitter = True
    # Celery's autoretry reads ``max_retries`` (via retry_kwargs it builds itself);
    # setting the class attribute is sufficient and avoids a mutable class default.
    max_retries = _env_int("SCF_TASK_MAX_RETRIES", 3)
    acks_late = True
    reject_on_worker_lost = True

    #: Namespaced so a workspace/task tuple never collides with another task's key.
    dedup_prefix = "forge:task:dedup"

    def dedup_key(self, idem_key: str) -> str:
        """Namespace an idempotency token under this task's name."""
        return f"{self.dedup_prefix}:{self.name}:{idem_key}"

    def is_duplicate(self, idem_key: str | None, *, ttl_s: int | None = None) -> bool:
        """Return ``True`` when ``idem_key`` was already claimed for this task.

        ``None``/empty keys are never duplicates (idempotency is opt-in). The
        first claim returns ``False`` and reserves the slot while the task runs and,
        once it has ended, for the TTL; every other delivery meanwhile returns ``True``
        so the caller can skip the side effect. The task's own retry, or a delivery
        after the claiming worker died, claims the slot afresh.
        """
        if not idem_key:
            return False
        # An admin's retry of a failed task (#950) claims its own key: the failed one still
        # holds the first.
        if retry := self.request.get(RETRY_HEADER):
            idem_key = f"{idem_key}:retry:{retry}"
        backend, key = resolve_dedup_backend(), self.dedup_key(idem_key)
        ttl_s = ttl_s or _DEDUP_TTL_S
        if self.request.called_directly:  # not in a worker: nothing would end a lease
            return backend.seen(key, ttl_s=ttl_s)
        if not backend.seen(key, ttl_s=_LEASE_S):
            self.request.dedup_lease = _Lease(backend, key, ttl_s=ttl_s)
            return False
        if (self.request.delivery_info or {}).get("redelivered"):
            # The worker may have died with its lease not yet lapsed: ask again once it has.
            raise self.retry(countdown=_LEASE_S + 1)
        return True


def configure_reliability(
    app: celery.Celery, settings: WorkerReliabilitySettings | None = None
) -> WorkerReliabilitySettings:
    """Apply the env-driven reliability knobs to ``app``.

    Bounds in-flight work (fair prefetch), caps per-child task count (memory),
    sets soft/hard time limits (runaway tasks), keeps the broker's visibility timeout
    above the hard limits (no redelivery of a task still running), and turns on
    ``acks_late`` + ``reject_on_worker_lost`` (interrupted tasks re-queue). Returns the resolved
    settings so callers/tests can assert what was applied.
    """
    cfg = settings or WorkerReliabilitySettings.from_env()
    app.conf.worker_prefetch_multiplier = cfg.prefetch_multiplier
    app.conf.worker_max_tasks_per_child = cfg.max_tasks_per_child
    app.conf.task_soft_time_limit = cfg.task_soft_time_limit
    app.conf.task_time_limit = cfg.task_time_limit
    _set_visibility_timeout(app, max(cfg.task_time_limit, cfg.agent_run_time_limit))
    app.conf.task_acks_late = cfg.acks_late
    app.conf.task_reject_on_worker_lost = cfg.reject_on_worker_lost
    app.conf.task_default_retry_delay = 1
    return cfg


def fit_visibility_timeout(app: celery.Celery) -> int:
    """Raise the visibility timeout above the longest hard limit of any registered task.

    Called once the worker has imported its task modules, before it connects, so a
    task with its own limit (the knowledge sync, the agent run) is never delivered
    twice while it still runs. Returns the timeout set.
    """
    limits = [app.conf.task_time_limit or 0]
    limits += [task.time_limit or 0 for task in app.tasks.values()]
    return _set_visibility_timeout(app, max(limits))


def _set_visibility_timeout(app: celery.Celery, longest_hard_limit: int) -> int:
    timeout = max(REDIS_VISIBILITY_TIMEOUT, longest_hard_limit + 300)
    app.conf.broker_transport_options = {
        **(app.conf.broker_transport_options or {}),
        "visibility_timeout": timeout,
    }
    return timeout


def transient_errors() -> Iterable[type[BaseException]]:
    """The exception types treated as retryable (test/introspection seam)."""
    return (TransientError,)
