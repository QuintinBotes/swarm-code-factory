"""Reading sources again when they are due, and the task that reads one by its fetcher (#778).

* ``scf.knowledge.refresh_sources`` — beat: start a sync of every source whose time has
  come, whatever its kind, the way the page's button does.
* ``scf.knowledge.sync_connector`` — one sync of a web page, a feed or an MCP server.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from scf_api.services.source_sync import RefreshJob, refresh_job, start_run
from scf_contracts.enums import SyncMode
from scf_db.session import create_session_factory
from scf_knowledge.mcp_indexer import SyncDirection
from scf_knowledge.schedule import OpenRunError, due_sources, take_due
from scf_worker.beat import SOURCE_REFRESH_TASK
from scf_worker.celery_app import celery_app
from scf_worker.indexer import build_knowledge_service
from scf_worker.reliability import ScfTask
from scf_worker.syncer import (
    SYNC_TIME_LIMIT,
    _fail_run,
    _settle,
    _start_run,
    knowledge_sync_root,
)
from scf_worker.tasks.knowledge_mcp import run_sync

logger = logging.getLogger(__name__)

__all__ = ["refresh_sources", "refresh_sources_task", "sync_connector_task"]


def _send(job: RefreshJob, run_id: str) -> None:  # pragma: no cover - prod seam
    celery_app.send_task(job.task, kwargs={**job.kwargs, "sync_run_id": run_id})


def refresh_sources(
    factory: sessionmaker[Session],
    *,
    send: Callable[[RefreshJob, str], None] = _send,
    now: datetime | None = None,
) -> list[str]:
    """Start a sync of each source that is due; their ids. One's trouble stops no other."""
    moment = now or datetime.now(UTC)
    with factory() as session:
        due = due_sources(session, now=moment)
    started = []
    for source_id in due:
        try:
            with factory() as session:
                source = take_due(session, source_id, now=moment)
                session.commit()
            if source is None:  # another sweep took it
                continue
            job = refresh_job(source, knowledge_sync_root())
            start_run(factory, source_id, SyncMode.FULL, partial(send, job))
            started.append(str(source_id))
        except OpenRunError:
            continue  # it is being read right now
        except Exception:
            logger.warning("could not refresh source %s", source_id, exc_info=True)
    return started


@celery_app.task(name=SOURCE_REFRESH_TASK)
def refresh_sources_task() -> list[str]:  # pragma: no cover - prod seam
    return refresh_sources(create_session_factory())


@celery_app.task(
    bind=True,
    base=ScfTask,
    name="scf.knowledge.sync_connector",
    soft_time_limit=SYNC_TIME_LIMIT,
    time_limit=SYNC_TIME_LIMIT + 300,
)
def sync_connector_task(self: ScfTask, source_id: str, *, sync_run_id: str) -> dict[str, Any]:
    """One sync of ``source_id``, in the run that whoever asked for it recorded."""
    service = build_knowledge_service()
    if (refusal := _start_run(service, sync_run_id)) is not None:
        return refusal
    try:
        report = run_sync(
            source_id,
            SyncDirection.incremental,
            session_factory=service.session_factory,
            store=service,
            run_id=sync_run_id,
        )
    except Exception as exc:  # what a sync finds wrong is in its report: this is SCF's own trouble
        _fail_run(service, sync_run_id, exc)
        _settle(service, source_id, ok=False)
        raise
    return report.model_dump(mode="json")
