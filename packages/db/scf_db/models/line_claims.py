"""File claims and the integration slot of parallel line runs (#183, spec 002 FR-018/19).

A :class:`LinePathClaim` row says a line run has changed ``path`` in ``repo``; while
its lease lasts, another run of the workspace that changes the same path is held. A
:class:`LineIntegrationSlot` row is the one turn per repository to bring a run branch
up to date with its base branch. Both carry a lease, so a dead worker blocks no one
for longer than it. :mod:`scf_db.line_claims` reads and writes them.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import WorkspaceScopedModel


class LinePathClaim(WorkspaceScopedModel):
    """One repository-relative path a line run changed on its branch."""

    __tablename__ = "line_path_claim"
    __table_args__ = (
        UniqueConstraint("workflow_run_id", "repo", "path", name="uq_line_path_claim_run_path"),
        Index("ix_line_path_claim_repo", "workspace_id", "repo"),
    )

    workflow_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workflow_run.id", ondelete="CASCADE"), nullable=False
    )
    #: ``owner/name``.
    repo: Mapped[str] = mapped_column(String(255), nullable=False)
    path: Mapped[str] = mapped_column(String(1024), nullable=False)
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class LineIntegrationSlot(WorkspaceScopedModel):
    """A repository's integration turn: free, or held by one run until its lease ends."""

    __tablename__ = "line_integration_slot"
    __table_args__ = (
        UniqueConstraint("workspace_id", "repo", name="uq_line_integration_slot_repo"),
    )

    repo: Mapped[str] = mapped_column(String(255), nullable=False)
    #: No FK: a deleted run's slot reads as free once its lease ends.
    holder_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


__all__ = ["LineIntegrationSlot", "LinePathClaim"]
