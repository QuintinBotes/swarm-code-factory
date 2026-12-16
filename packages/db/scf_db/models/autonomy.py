"""``repository_autonomy``: how far a repository runs without a person, and why (#624, ADR-0021).

One row per repository connection and path area (``""`` is the whole repository). The
level is ``supervised``, ``exception_only`` or ``dark``. ``history`` keeps every change
of level, oldest first, as ``{"from", "to", "cause", "actor", "at"}``; ``actor`` is
``user:<id>`` for a person or ``fuse`` for an automatic drop. Only SCF's own services
write it (``scf_api.services.autonomy``).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import WorkspaceScopedModel, json_type


class RepositoryAutonomy(WorkspaceScopedModel):
    """The autonomy level of one repository (or one path area of it), and its history."""

    __tablename__ = "repository_autonomy"
    __table_args__ = (
        UniqueConstraint(
            "repository_connection_id", "path_area", name="uq_repository_autonomy_area"
        ),
    )

    repository_connection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("repository_connection.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: A path prefix the level covers; ``""`` for the whole repository.
    path_area: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="supervised")
    #: When the current level began: the ``dark`` bar counts days held at ``exception_only``.
    level_since: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: The next level the factory proposes, until an admin confirms it or the fuse clears it.
    proposed_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    proposed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: An admin's record of open critical or high security work; ``None`` until recorded.
    open_security_work: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    security_recorded_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    security_recorded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    history: Mapped[list[Any]] = mapped_column(json_type(), default=list, nullable=False)


__all__ = ["RepositoryAutonomy"]
