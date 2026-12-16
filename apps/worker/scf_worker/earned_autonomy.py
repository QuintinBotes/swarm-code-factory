"""Propose promotions and trip fuses on schedule (#624, ADR-0021).

The rules are :mod:`scf_api.services.autonomy`'s. Here they run on every connected
repository: the fuse every few minutes, and the bar for the next level hourly. Readiness
(#609) is asked last, and only when every other condition passes: it starts a sandbox.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services import autonomy
from scf_db.benchmark_checks import promotion_hold
from scf_db.factory_pause import autonomy_stopped
from scf_db.models import RepositoryAutonomy, RepositoryConnection
from scf_db.session import create_session_factory
from scf_obs.analytics.factory import SqlFactoryMetricsReader
from scf_worker.celery_app import celery_app
from scf_worker.readiness import readiness_gaps
from scf_worker.tasks.integration_queue import repository_rules

__all__ = [
    "FUSE_TASK",
    "PROPOSE_TASK",
    "RISK_RULES_TASK",
    "check_fuses",
    "propose_promotions",
    "risk_rules_task",
]

logger = logging.getLogger(__name__)

FUSE_TASK = "scf.autonomy.check_fuses"
PROPOSE_TASK = "scf.autonomy.propose_promotions"
RISK_RULES_TASK = "scf.repository.risk_rules"

#: ``(factory, workspace, repository, base branch) -> gaps``; empty when ready.
Readiness = Callable[[sessionmaker[Session], uuid.UUID, str, str], list[dict[str, str]]]


def _readiness(
    factory: sessionmaker[Session], workspace_id: uuid.UUID, repo: str, base: str
) -> list[dict[str, str]]:
    return readiness_gaps(factory, workspace_id=workspace_id, repo=repo, base=base)


def check_fuses(factory: sessionmaker[Session], *, now: datetime | None = None) -> int:
    """Trip the fuse of each repository with two bad policy-approved changes; how many."""
    now = now or datetime.now(UTC)
    tripped = 0
    with factory() as session:
        rows = session.execute(
            select(RepositoryAutonomy, RepositoryConnection.name).join(
                RepositoryConnection,
                RepositoryConnection.id == RepositoryAutonomy.repository_connection_id,
            )
        ).tuples()
        for row, name in rows:
            cause = autonomy.fuse_cause(session, row, name, now=now)
            tripped += cause is not None and autonomy.trip_fuse(session, row, cause, now=now)
        session.commit()
    return tripped


def propose_promotions(
    factory: sessionmaker[Session],
    *,
    readiness: Readiness = _readiness,
    now: datetime | None = None,
) -> int:
    """Open a proposal for each repository that meets its next level's bar; how many."""
    now = now or datetime.now(UTC)
    metrics = SqlFactoryMetricsReader(factory)
    proposed = 0
    with factory() as session:
        connections = session.scalars(
            select(RepositoryConnection).where(RepositoryConnection.is_active.is_(True))
        ).all()
        for conn in connections:
            row = autonomy.autonomy_row(session, conn)
            if row.proposed_level or autonomy.next_level(row.level) is None:
                continue
            if autonomy_stopped(session, conn.workspace_id, [conn.name]):
                continue
            if promotion_hold(session, conn.workspace_id):  # a benchmark regressed (#627)
                continue
            ev = autonomy.gather(session, row, conn.name, metrics, now=now, ready=None)
            conditions = autonomy.next_conditions(ev, row.level)
            if any(not c.passed for c in conditions if c.name != "ready"):
                continue
            try:
                gaps = readiness(factory, conn.workspace_id, conn.name, conn.default_branch)
            except Exception:  # the code host could not be reached: no fact about readiness
                logger.warning("could not check the readiness of %s", conn.name, exc_info=True)
                continue
            conditions = autonomy.next_conditions(replace(ev, ready=not gaps), row.level)
            level = row.level
            autonomy.lock(session, row)  # a fuse may have tripped meanwhile
            if row.level != level or autonomy_stopped(session, conn.workspace_id, [conn.name]):
                continue
            proposed += autonomy.propose(session, row, conditions, now=now)
        session.commit()
    return proposed


@celery_app.task(name=FUSE_TASK)
def check_fuses_task() -> int:  # pragma: no cover - prod seam
    return check_fuses(create_session_factory())


@celery_app.task(name=PROPOSE_TASK)
def propose_promotions_task() -> int:  # pragma: no cover - prod seam
    return propose_promotions(create_session_factory())


@celery_app.task(name=RISK_RULES_TASK)
def risk_rules_task(workspace_id: str, repo: str, base: str) -> dict[str, Any] | None:
    """The ``risk_rules`` of the policy on ``base``, for the API's autonomy route."""
    rules = repository_rules(uuid.UUID(workspace_id), repo, base)
    return rules.model_dump(mode="json", by_alias=True) if rules is not None else None
