"""Sandbox reaper task + worker-boot reap hook (F19 AC12).

Removes orphaned ``scf.sandbox=true`` containers left by worker crashes. Runs on
a Celery beat (``sandbox.reap_orphans``) and once on worker boot (``worker_ready``).

The agent-runtime ``reap_orphans`` is ``scf_db``-free; this module — which owns the
``scf_db`` session — resolves which runs ended lately, and when, and passes
those in; the providers match them to the run id in each sandbox's labels. Everything
is defensive: a missing daemon/DB degrades to a no-op rather than crashing the worker.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import DateTime, cast, select
from sqlalchemy.orm import Session, sessionmaker

from scf_agent.sandbox import SandboxSettings, build_sandbox_provider, reap_orphans
from scf_contracts import CONTAINER_BACKED_KINDS, SandboxProvider
from scf_db.models import AgentRun
from scf_db.models.enums import RunStatus
from scf_db.session import create_session_factory
from scf_worker.celery_app import celery_app

__all__ = [
    "ended_runs",
    "reap_on_worker_ready",
    "reap_orphans_task",
    "run_reap_pass",
]

_TERMINAL_STATUSES = (
    RunStatus.SUCCEEDED,
    RunStatus.FAILED,
    RunStatus.ESCALATED,
    RunStatus.CANCELLED,
)


def ended_runs(session: Session, *, since: datetime) -> dict[str, datetime]:
    """Each agent run that ended after ``since``, and when."""
    # The column has no time zone; Postgres wrote it in the session's, and reads it back so.
    ended_at = cast(AgentRun.completed_at, DateTime(timezone=True))
    stmt = select(AgentRun.id, ended_at).where(
        AgentRun.status.in_(_TERMINAL_STATUSES), ended_at > since
    )
    return {str(run_id): ended for run_id, ended in session.execute(stmt)}


def _collect_ended_runs(
    settings: SandboxSettings,
    session_factory: sessionmaker[Session] | None,
) -> dict[str, datetime]:
    if settings.kind not in CONTAINER_BACKED_KINDS:
        return {}  # the worktree provider never orphans a container; skip the DB
    # What an older run left is past the TTL already.
    since = datetime.now(UTC) - timedelta(seconds=settings.max_ttl_seconds)
    factory = session_factory or create_session_factory()
    try:
        with factory() as session:
            return ended_runs(session, since=since)
    except Exception:  # DB unavailable -> reap on TTL/exit heuristics only
        return {}


def run_reap_pass(
    *,
    provider: SandboxProvider | None = None,
    settings: SandboxSettings | None = None,
    session_factory: sessionmaker[Session] | None = None,
) -> dict[str, Any]:
    """Run one reap pass; returns ``{removed, kind}``. Injectable for tests."""
    resolved = settings or SandboxSettings.from_env()
    # build_sandbox_provider's concrete providers type create() to their own session
    # subclass, so mypy won't accept them as the SandboxProvider protocol; the reaper
    # only reads .kind/.reap_orphans, so narrowing at this boundary is sound.
    prov: SandboxProvider = provider or build_sandbox_provider(resolved)  # type: ignore[assignment]
    ended = _collect_ended_runs(resolved, session_factory)
    removed = asyncio.run(reap_orphans(prov, ended_runs=ended))
    return {"removed": removed, "kind": resolved.kind.value}


@celery_app.task(name="sandbox.reap_orphans")
def reap_orphans_task() -> dict[str, Any]:
    """Beat task: reap orphaned sandbox containers."""
    return run_reap_pass()


def reap_on_worker_ready(**_kwargs: Any) -> None:
    """``worker_ready`` hook: one reap pass on boot (best-effort)."""
    with contextlib.suppress(Exception):
        run_reap_pass()


def _connect_worker_ready() -> Callable[..., None]:
    from celery.signals import worker_ready

    worker_ready.connect(reap_on_worker_ready, weak=False)
    return reap_on_worker_ready


_connect_worker_ready()
