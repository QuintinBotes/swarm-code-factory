"""How long a workspace keeps its runs' logs and unused search content (#949)."""

from __future__ import annotations

from sqlalchemy import Integer, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import WorkspaceScopedModel

__all__ = ["WorkspaceRetention"]


class WorkspaceRetention(WorkspaceScopedModel):
    """One row per workspace; no row, or an empty column, keeps that kind forever."""

    __tablename__ = "workspace_retention"
    __table_args__ = (UniqueConstraint("workspace_id", name="uq_workspace_retention_workspace"),)

    #: Days after a run finished that its events, recordings and steps are kept.
    run_log_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Days after a knowledge source last synced that its search content is kept.
    index_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
