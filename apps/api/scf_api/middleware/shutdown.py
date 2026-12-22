"""Graceful shutdown + readiness state (HARD-11).

FastAPI ``create_app`` gains a ``lifespan`` that, on SIGTERM / process shutdown,
flips the readiness flag so a load balancer stops routing new traffic, drains
in-flight requests for a bounded grace period, then disposes the DB engine,
closes the Redis pool, and flushes the telemetry exporters — so a rolling
restart never drops a request or loses an audit row.

``/health`` (liveness) stays ``200`` while the process is up; the new
``/health/ready`` (readiness) returns ``503`` the instant draining begins.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastapi import FastAPI
    from starlette.types import ASGIApp, Receive, Scope, Send

    from scf_api.observability.health import HealthSampler

__all__ = [
    "InFlightMiddleware",
    "ShutdownState",
    "current_state",
    "dispose_db_engine",
    "flush_exporters",
    "lifespan",
    "set_current_state",
    "shutdown_close_redis",
    "start_health_sampler",
]

logger = logging.getLogger(__name__)


class ShutdownState:
    """Process serving/draining flag plus an in-flight request counter.

    ``is_serving`` starts ``True`` so readiness is healthy even when the app is
    built without a lifespan (many unit tests). ``begin_drain`` flips it to
    ``False`` (readiness → 503); the lifespan then waits for ``in_flight`` to
    reach zero (bounded by the drain grace) before tearing resources down.
    """

    def __init__(self, *, serving: bool = True) -> None:
        self._serving = serving
        self._in_flight = 0
        self._lock = threading.Lock()

    @property
    def is_serving(self) -> bool:
        return self._serving

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    def mark_serving(self) -> None:
        self._serving = True

    def begin_drain(self) -> None:
        """Stop advertising readiness; new traffic should be drained away."""
        self._serving = False

    def enter_request(self) -> None:
        with self._lock:
            self._in_flight += 1

    def exit_request(self) -> None:
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)


class InFlightMiddleware:
    """ASGI middleware counting in-flight HTTP requests for the drain wait."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state = current_state()
        state.enter_request()
        try:
            await self.app(scope, receive, send)
        finally:
            state.exit_request()


_CURRENT: ShutdownState | None = None
_CURRENT_LOCK = threading.Lock()


def current_state() -> ShutdownState:
    """Return the process-wide shutdown state (created serving by default)."""
    global _CURRENT
    with _CURRENT_LOCK:
        if _CURRENT is None:
            _CURRENT = ShutdownState()
        return _CURRENT


def set_current_state(state: ShutdownState | None) -> None:
    """Replace the process-wide shutdown state (lifespan / test seam)."""
    global _CURRENT
    with _CURRENT_LOCK:
        _CURRENT = state


# --------------------------------------------------------------------------- #
# Resource teardown hooks (module-level so tests can spy/monkeypatch them).    #
# --------------------------------------------------------------------------- #


def dispose_db_engine() -> None:
    """Dispose the process-wide SQLAlchemy engine if one was ever built.

    Uses the ``lru_cache`` on :func:`scf_api.db.get_engine` to avoid *creating*
    an engine just to dispose it — only an already-materialized pool is closed.
    """
    from scf_api.db import get_engine

    if get_engine.cache_info().currsize:  # engine was built at least once
        get_engine().dispose()


def shutdown_close_redis(redis_client: Any | None) -> None:
    """Close a Redis client/pool if one is held (best-effort)."""
    if redis_client is None:
        return
    close = getattr(redis_client, "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            close()


def flush_exporters() -> None:
    """Flush OTel/audit exporters so no telemetry is lost on restart."""
    with contextlib.suppress(Exception):
        from scf_obs.telemetry import flush_telemetry  # type: ignore[attr-defined]

        flush_telemetry()


def start_health_sampler(database_url: str) -> HealthSampler | None:
    """Sample the platform for Prometheus, when this process serves it metrics (#941)."""
    from sqlalchemy import NullPool

    from scf_api.observability.health import HealthSampler
    from scf_db import create_db_engine
    from scf_obs.metrics import RecordingMetrics, get_metrics
    from scf_obs.settings import ObsSettings

    metrics = get_metrics()
    if ObsSettings.from_env().metrics_port is None or not isinstance(metrics, RecordingMetrics):
        return None
    # Its own connection: a full pool in the API must not read as a database that is down.
    timeout = {"connect_timeout": 5} if database_url.startswith("postgresql") else {}
    engine = create_db_engine(database_url, poolclass=NullPool, connect_args=timeout)
    sampler = HealthSampler(metrics, engine)
    sampler.start()
    return sampler


async def _drain(state: ShutdownState, *, timeout_s: float) -> None:
    """Wait up to ``timeout_s`` for in-flight requests to complete."""
    deadline = asyncio.get_event_loop().time() + max(0.0, timeout_s)
    while state.in_flight > 0 and asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.05)


def warn_if_repository_runs_are_refused(environment: str) -> bool:
    """Say at startup that this instance cannot change repositories (#377).

    Outside development a repository-changing run needs the durable engine (#277);
    a stack without it, such as the single-user compose file, refuses every one.
    """
    from scf_workflow.temporal.config import TemporalSettings

    backend = TemporalSettings().workflow_engine_backend
    if environment == "development" or backend == "temporal":
        return False
    logger.warning(
        "durable engine off (WORKFLOW_ENGINE_BACKEND=%s): this instance cannot change "
        "repositories; every repository-changing agent run is refused "
        "(ungoverned_run_refused). Set WORKFLOW_ENGINE_BACKEND=temporal with a "
        "Temporal server to run them.",
        backend,
    )
    return True


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Startup: mark serving. Shutdown: drain, then tear resources down.

    On shutdown the sequence is: flip readiness to 503 (``begin_drain``), wait up
    to ``SCF_SHUTDOWN_DRAIN_SECONDS`` for in-flight work, dispose the DB engine,
    close the Redis pool, flush the telemetry exporters.
    """
    from scf_api.db import get_engine, limit_lock_waits
    from scf_api.realtime.broadcaster import shutdown_realtime, startup_realtime
    from scf_api.routers.knowledge import get_configured_embedder
    from scf_api.settings import get_settings
    from scf_knowledge.reranker import check_rerank_provider

    settings = get_settings()
    # ADR-0018: a bad embedder config refuses at startup, not on the first
    # /knowledge/* request while health stays 200. Warm only the embedder
    # (this opens no DB connection); a ValueError/RuntimeError from the
    # factory propagates and the process does not start serving.
    get_configured_embedder()
    if settings.rerank_enabled:
        check_rerank_provider(settings.rerank_provider)
    warn_if_repository_runs_are_refused(settings.environment)
    limit_lock_waits(get_engine())
    state = ShutdownState(serving=True)
    set_current_state(state)
    app.state.shutdown_state = state
    # RT-2: wire the Redis pub/sub broadcaster when selected (no-op for the
    # in-process default), connecting app.state.redis for the shared teardown.
    await startup_realtime(app, settings)
    sampler = start_health_sampler(settings.database_url)
    try:
        yield
    finally:
        if sampler is not None:
            sampler.stop()
        # RT-2: stop the subscriber loop + close the Redis client before the
        # generic teardown (which then sees app.state.redis already cleared).
        await shutdown_realtime(app)
        state.begin_drain()
        drain_seconds = float(getattr(settings, "shutdown_drain_seconds", 30))
        await _drain(state, timeout_s=drain_seconds)
        dispose_db_engine()
        shutdown_close_redis(getattr(app.state, "redis", None))
        flush_exporters()
        # Clear the process-wide reference once teardown completes. In production
        # the ASGI server has stopped serving by now; in a reused test process
        # this prevents a finished app's drained state from making the next
        # (lifespan-less) app's readiness probe report 503.
        set_current_state(None)
