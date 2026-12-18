"""The changes that landed or closed in a window, with their outcome verdicts (#618).

The window selects a change when its attempt settled, as the factory metrics do, so
the counts are those of ``GET /observability/analytics/factory`` for that window:
``landed`` is ``cost_per_merged_change``'s denominator and ``reverted`` is
``revert_rate``'s numerator.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_contracts import IncidentSeverity
from scf_db.models import ChangeOutcome, ChangeVerdict
from scf_db.models.planning import Incident
from scf_obs.analytics.factory import (
    LANDED,
    OBSERVATION_DAYS,
    Attempt,
    SqlFactoryMetricsReader,
)
from scf_obs.outcome import SqlOutcomeStore
from scf_obs.outcome.verdict import VerdictName, decide_verdict

__all__ = ["Change", "ChangeList", "LinkedIncident", "list_changes"]


class LinkedIncident(BaseModel):
    """An incident attributed to the deployment that shipped the change."""

    id: uuid.UUID
    title: str
    severity: IncidentSeverity
    detected_at: datetime


class Change(BaseModel):
    """One pull request of an attempt, merged (``landed``) or not (``closed``)."""

    id: uuid.UUID
    agent_run_id: uuid.UUID
    workflow_run_id: uuid.UUID | None
    task_id: uuid.UUID | None
    repository: str
    pr_number: int
    outcome: Literal["landed", "closed"]
    outcome_at: datetime
    #: Reverted within 30 days of landing, the revert rate's rule.
    reverted: bool
    reverted_at: datetime | None
    reverted_by_pr_number: int | None
    incidents: list[LinkedIncident]
    #: ``None`` for a closed change: only a landed one gets a verdict.
    verdict: VerdictName | None


class ChangeList(BaseModel):
    since: datetime
    until: datetime
    repository: str | None
    #: Counts over the whole window, whatever page ``items`` is.
    landed: int
    closed: int
    reverted: int
    items: list[Change]


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _reverted(attempt: Attempt) -> bool:
    return (
        attempt.outcome == LANDED
        and attempt.outcome_at is not None
        and attempt.reverted_at is not None
        and attempt.reverted_at - attempt.outcome_at <= timedelta(days=OBSERVATION_DAYS)
    )


def list_changes(
    session: Session,
    reader: SqlFactoryMetricsReader,
    outcomes: SqlOutcomeStore,
    *,
    workspace_id: uuid.UUID,
    since: datetime,
    until: datetime,
    repository: str | None,
    limit: int,
    offset: int,
) -> ChangeList:
    """One page of the window's changes, newest outcome first."""
    attempts = {
        a.run_id: a
        for a in reader.attempts(
            workspace_id=workspace_id, since=since, until=until, repository=repository
        )
        if a.outcome is not None and (at := a.settled_at) is not None and since <= at < until
    }
    rows = session.scalars(
        select(ChangeOutcome)
        .where(
            ChangeOutcome.workspace_id == workspace_id,
            ChangeOutcome.agent_run_id.in_(attempts),
        )
        .order_by(ChangeOutcome.outcome_at.desc(), ChangeOutcome.id)
        .limit(limit)
        .offset(offset)
    ).all()
    landed = [row for row in rows if row.outcome == LANDED]
    signals = outcomes.signals(session, workspace_id, landed)
    verdicts: dict[uuid.UUID, Any] = dict(
        session.execute(
            select(ChangeVerdict.change_outcome_id, ChangeVerdict.verdict).where(
                ChangeVerdict.workspace_id == workspace_id,
                ChangeVerdict.change_outcome_id.in_([row.id for row in landed]),
            )
        ).all()
    )
    now = datetime.now(UTC)
    for change_id, (found, window) in signals.items():
        if change_id not in verdicts:  # the sweep has not reached it yet
            verdicts[change_id] = decide_verdict(found, now=now, window=window).verdict
    incidents = {
        row.id: row
        for row in session.scalars(
            select(Incident).where(
                Incident.workspace_id == workspace_id,
                Incident.id.in_([i for s, _ in signals.values() for i, _ in s.incidents]),
            )
        )
    }
    items = []
    for row in rows:
        attempt = attempts[row.agent_run_id]
        linked = signals[row.id][0].incidents if row.id in signals else ()
        items.append(
            Change(
                id=row.id,
                agent_run_id=row.agent_run_id,
                workflow_run_id=attempt.workflow_run_id,
                task_id=attempt.task_id,
                repository=row.repo_full_name,
                pr_number=row.pr_number,
                outcome="landed" if row.outcome == LANDED else "closed",
                outcome_at=_utc(row.outcome_at),
                reverted=_reverted(attempt),
                reverted_at=attempt.reverted_at,
                reverted_by_pr_number=row.reverted_by_pr_number,
                incidents=[
                    LinkedIncident(
                        id=incident_id,
                        title=incidents[incident_id].title,
                        severity=IncidentSeverity(incidents[incident_id].severity.value),
                        detected_at=_utc(detected),
                    )
                    for incident_id, detected in linked
                ],
                verdict=verdicts.get(row.id),
            )
        )
    total_landed = sum(a.outcome == LANDED for a in attempts.values())
    return ChangeList(
        since=since,
        until=until,
        repository=repository,
        landed=total_landed,
        closed=len(attempts) - total_landed,
        reverted=sum(map(_reverted, attempts.values())),
        items=items,
    )
