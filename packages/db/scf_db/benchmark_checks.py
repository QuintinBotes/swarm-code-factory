"""Scheduled benchmark checks (#627): the workspace setting, the rows and the promotion hold.

A check is one :class:`BenchmarkSubmission` row with ``agent_mode="scheduled"``,
never shown on a leaderboard. Its ``status`` says where it is: ``pending`` (queued),
``scoring`` (running), ``scored`` (measured, within the margin of the frozen
baseline), ``flagged`` (measured, a regression beyond the margin) or ``rejected``
(could not be measured). Its ``config`` holds the model ids, the policy digest and
the prompts digest it ran under, so a drift can be traced to what changed. The
frozen baseline is the suite's :class:`SelfEvalBaseline` row for the workspace.
"""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from scf_db.models import Workspace
from scf_db.models.benchmark import BenchmarkSubmission, BenchmarkSuite

#: ``BenchmarkSubmission.agent_mode`` of a scheduled check; refused on external ingest.
SCHEDULED = "scheduled"
#: The key of :class:`BenchmarkSchedule` in ``Workspace.settings``.
SETTING = "benchmarks"
OPEN = ("pending", "scoring")
MEASURED = ("scored", "flagged")


class BenchmarkSchedule(BaseModel):
    """Whether, how often and against what margin a workspace's benchmarks run."""

    model_config = ConfigDict(extra="forbid")

    #: Off by default: every check of forge-factory-bench spends on model calls.
    enabled: bool = False
    interval_days: int = Field(default=7, ge=1, le=90)
    #: How far below the frozen baseline a resolve rate may fall before it is a regression.
    margin: float = Field(default=0.15, ge=0.0, le=0.5)


def schedule(session: Session, workspace_id: uuid.UUID) -> BenchmarkSchedule:
    """The workspace's schedule; an unreadable one is the default, which is off."""
    workspace = session.get(Workspace, workspace_id)
    stored = (workspace.settings or {}).get(SETTING) if workspace is not None else None
    try:
        return BenchmarkSchedule.model_validate(stored or {})
    except ValidationError:
        return BenchmarkSchedule()


def checks(workspace_id: uuid.UUID) -> Select[BenchmarkSubmission, BenchmarkSuite]:
    """The workspace's checks with their suites, newest first."""
    return (
        select(BenchmarkSubmission, BenchmarkSuite)
        .join(BenchmarkSuite, BenchmarkSuite.id == BenchmarkSubmission.benchmark_suite_id)
        .where(
            BenchmarkSubmission.workspace_id == workspace_id,
            BenchmarkSubmission.agent_mode == SCHEDULED,
        )
        .order_by(BenchmarkSubmission.submitted_at.desc(), BenchmarkSubmission.id)
    )


def promotion_hold(session: Session, workspace_id: uuid.UUID) -> str | None:
    """Why autonomy may not be promoted in this workspace now, or ``None``.

    Held while the newest measured check of any suite is a regression beyond its
    margin. A person clears it by accepting that result as the new baseline.
    """
    seen: set[str] = set()
    rows = session.execute(
        checks(workspace_id).where(BenchmarkSubmission.status.in_(MEASURED))
    ).all()
    for check, suite in rows:
        if suite.slug in seen:
            continue
        seen.add(suite.slug)
        if check.status == "flagged":
            config: dict[str, Any] = check.config or {}
            return (
                f"benchmark_regression: {suite.slug} {suite.version} resolved "
                f"{check.composite_score:.0%}, baseline {config.get('baseline_rate', 0):.0%}, "
                f"margin {config.get('margin', 0):.0%}"
            )
    return None


__all__ = [
    "MEASURED",
    "OPEN",
    "SCHEDULED",
    "SETTING",
    "BenchmarkSchedule",
    "checks",
    "promotion_hold",
    "schedule",
]
