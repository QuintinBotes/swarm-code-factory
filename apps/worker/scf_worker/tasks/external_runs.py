"""The runs external runners execute, on the worker's side (#208, #261).

``agent.prepare_external_run`` and ``agent.close_out_external_run`` are sent by the API. The
beat sweep ends the runs whose runner went away and sends again what a lost message or a
dead worker left undone.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from scf_api.services.external_runs import (
    end_revoked_runs,
    end_unawaited_runs,
    expire_leases,
)
from scf_db.models import AgentRun, ExternalRun
from scf_db.models.enums import RunStatus
from scf_db.session import create_session_factory
from scf_worker.beat import EXTERNAL_RUN_SWEEP_TASK
from scf_worker.celery_app import celery_app
from scf_worker.external_delivery import close_out_external_run, prepare_external_run
from scf_worker.launched_runs import _close_out_lease

#: How long the API's own message has before the sweep sends the work again.
_GRACE = timedelta(minutes=5)


@celery_app.task(name="agent.prepare_external_run")
def prepare_external_run_task(run_id: str) -> bool:
    return prepare_external_run(uuid.UUID(run_id))


@celery_app.task(name="agent.close_out_external_run")
def close_out_external_run_task(run_id: str) -> bool:
    return close_out_external_run(uuid.UUID(run_id))


def undone(session: Session, now: datetime) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    """The runs still to prepare, and the runs still to close out."""
    prepare = session.scalars(
        select(ExternalRun.agent_run_id)
        .join(AgentRun, AgentRun.id == ExternalRun.agent_run_id)
        .where(
            ExternalRun.repo.is_not(None),
            ExternalRun.base_commit.is_(None),
            ExternalRun.ended_at.is_(None),
            ExternalRun.created_at < now - _GRACE,
            AgentRun.status == RunStatus.PENDING,
        )
    )
    close = session.scalars(
        select(ExternalRun.agent_run_id).where(
            ExternalRun.bundle.is_not(None),
            ExternalRun.ended_at < now - _GRACE,
            or_(
                ExternalRun.closing_since.is_(None),
                ExternalRun.closing_since < now - _close_out_lease(),
            ),
        )
    )
    return list(prepare), list(close)


@celery_app.task(name=EXTERNAL_RUN_SWEEP_TASK)
def expire_external_run_leases() -> int:
    """Beat entrypoint: fail every run whose lease, opt-in or workflow is over; how many."""
    with create_session_factory()() as session:
        ended = end_revoked_runs(session) + expire_leases(session) + end_unawaited_runs(session)
        prepare, close = undone(session, datetime.now(UTC))
    for run_id in prepare:
        prepare_external_run_task.delay(str(run_id))
    for run_id in close:
        close_out_external_run_task.delay(str(run_id))
    return ended
