"""``integration_queue_entry``: SCF's own queue of automatic integrations (#195).

One row per eligible change handed to the queue, keyed by repository and target
branch. The queue step takes the oldest active entry of a key under a row lock,
so at most one entry per key is processed at a time, in arrival order. An entry
ends ``integrated`` (with the host's commit) or ``left`` (with the reason).
"""

from __future__ import annotations

import uuid

from sqlalchemy import ForeignKey, Index, Integer, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import WorkspaceScopedModel

#: Entries still to process; ``updating`` waits for the host to update the branch, and
#: ``in_host_queue`` for the host's own queue to integrate it (#259).
ACTIVE_STATES = ("queued", "updating", "in_host_queue")


class IntegrationQueueEntry(WorkspaceScopedModel):
    """One change waiting for, or done with, its branch's integration queue."""

    __tablename__ = "integration_queue_entry"
    __table_args__ = (
        # The same change at the same head is queued once, however often it is handed in.
        UniqueConstraint(
            "workspace_id",
            "repository",
            "pr_number",
            "queued_head",
            name="uq_integration_queue_change",
        ),
        Index("ix_integration_queue_key", "workspace_id", "repository", "target_branch", "state"),
    )

    repository: Mapped[str] = mapped_column(String(255), nullable=False)
    target_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The head the change was found eligible at; ``head_sha`` follows branch updates.
    queued_head: Mapped[str] = mapped_column(String(64), nullable=False)
    head_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    merge_method: Mapped[str] = mapped_column(String(16), nullable=False)
    risk_class: Mapped[str] = mapped_column(String(16), nullable=False)
    classification_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("risk_classification.id", ondelete="CASCADE"), nullable=False
    )
    #: The standing authorisation relied on; ``None`` when a person approved this one.
    authorisation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    workflow_run_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workflow_run.id", ondelete="CASCADE"), nullable=True
    )
    #: Which queue integrates it: ``scf`` (SCF's own) or ``native`` (the host's, #259).
    queue: Mapped[str] = mapped_column(
        String(16), nullable=False, default="scf", server_default="scf"
    )
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)


__all__ = ["ACTIVE_STATES", "IntegrationQueueEntry"]
