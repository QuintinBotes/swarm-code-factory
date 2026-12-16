"""Evidence for the five factory metrics (spec 005 FR-009, #196).

``change_outcome`` holds the final state of an attempt's pull request and any
later revert; ``run_intervention`` holds the interventions SCF learns of from
GitHub deliveries (a review that requests changes, a commit by another identity).
Both are written by the GitHub webhook, keyed so a redelivery writes nothing new.
Gate rejections and escalations are read from ``approval_request`` and
``agent_run`` where they are already recorded. ``docs/metrics/factory-metrics.md``
defines the metrics over these rows.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import WorkspaceScopedModel, json_type

__all__ = [
    "CHANGE_CLOSED",
    "CHANGE_LANDED",
    "ChangeOutcome",
    "ChangeVerdict",
    "RunIntervention",
]

#: The pull request was merged.
CHANGE_LANDED = "landed"
#: The pull request was closed without being merged.
CHANGE_CLOSED = "closed"


class ChangeOutcome(WorkspaceScopedModel):
    """The final outcome of one attempt's pull request, and its revert if any."""

    __tablename__ = "change_outcome"
    __table_args__ = (
        Index("ix_change_outcome_pull_request", "repo_full_name", "pr_number"),
        Index("ix_change_outcome_merge_commit_sha", "merge_commit_sha"),
    )

    agent_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("agent_run.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    repo_full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    #: ``landed`` | ``closed``.
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    #: When it was merged, or closed without merging.
    outcome_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: The change itself owns its single repair item, serialized under its row lock.
    repair_item: Mapped[dict[str, Any] | None] = mapped_column(json_type(), nullable=True)
    #: Preserve the signed reference even if the original run is removed.
    original_change_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    #: When a later landed pull request reverted it; never cleared.
    reverted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reverted_by_pr_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: The full hash of the commit the merge put on the base branch, which a deploy
    #: names: a squash merge's hash is not the classified head's (#335).
    merge_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: When the change's first commit was authored, from the run that made it (#227).
    #: Recorded with a landing; ``None`` when the run did not report it.
    first_commit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RunIntervention(WorkspaceScopedModel):
    """One intervention by a person on an attempt, from a GitHub delivery."""

    __tablename__ = "run_intervention"
    __table_args__ = (
        Index("uq_run_intervention_source", "agent_run_id", "kind", "source_key", unique=True),
    )

    agent_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_run.id", ondelete="CASCADE"), nullable=False
    )
    #: ``review_changes_requested`` | ``foreign_commit``, or ``review_comment``, which
    #: counts as a person's touch and not as an intervention (#611).
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    #: What makes a redelivery the same intervention: the review id or the pushed head.
    source_key: Mapped[str] = mapped_column(String(255), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ChangeVerdict(WorkspaceScopedModel):
    """The current outcome verdict of one landed change, and the verdicts it replaced (#228).

    One row per change. ``scf_obs.outcome`` decides it; a changed verdict moves the
    previous one into ``history`` rather than overwriting it.
    """

    __tablename__ = "change_verdict"

    #: Its foreign key (CASCADE) is Postgres-only, in migration 0078: a model-level key
    #: would tie the metadata-built baseline's table to ``change_outcome`` before 0054.
    change_outcome_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), nullable=False, unique=True
    )
    #: ``worked`` | ``failed`` | ``pending`` | ``unmeasured``.
    verdict: Mapped[str] = mapped_column(String(16), nullable=False)
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: What decided it: ``[{"signal": ..., "at": ..., "ref": ...}]``.
    evidence: Mapped[list[Any]] = mapped_column(json_type(), default=list, nullable=False)
    #: Earlier verdicts, oldest first: ``[{"verdict", "decided_at", "evidence"}]``.
    history: Mapped[list[Any]] = mapped_column(json_type(), default=list, nullable=False)
