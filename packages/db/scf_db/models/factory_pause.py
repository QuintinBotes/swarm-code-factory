"""``factory_pause`` and ``factory_stop``: who stopped the factory, and who resumed it (#610).

A row is in force until ``resumed_at`` is set, and is kept after that as the record of it.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import ScfModel, WorkspaceScopedModel


class PauseMixin:
    """What a pause and a stop record alike."""

    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    #: ``user:<id>``, or ``cli:<login>`` for a command run on the host.
    paused_by: Mapped[str] = mapped_column(String(255), nullable=False)
    paused_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: Also cancel the runs in flight and take queued changes out of integration queues.
    cancel_in_flight: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    resumed_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    resumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resume_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)


class FactoryPause(PauseMixin, WorkspaceScopedModel):
    """The factory is paused for a workspace, or for one of its repositories."""

    __tablename__ = "factory_pause"
    __table_args__ = (
        # At most one pause in force per workspace and per repository.
        Index(
            "uq_factory_pause_workspace",
            "workspace_id",
            unique=True,
            postgresql_where=text("resumed_at IS NULL AND repository_connection_id IS NULL"),
            sqlite_where=text("resumed_at IS NULL AND repository_connection_id IS NULL"),
        ),
        Index(
            "uq_factory_pause_repository",
            "repository_connection_id",
            unique=True,
            postgresql_where=text("resumed_at IS NULL"),
            sqlite_where=text("resumed_at IS NULL"),
        ),
    )

    #: The one repository paused; ``None`` for the whole workspace.
    repository_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("repository_connection.id", ondelete="CASCADE"),
        nullable=True,
    )


class FactoryStop(PauseMixin, ScfModel):
    """The factory is stopped for every workspace: the kill switch."""

    __tablename__ = "factory_stop"


__all__ = ["FactoryPause", "FactoryStop"]
