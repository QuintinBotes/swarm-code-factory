"""Board routes: the repositories a board's items may change (#373).

A board is a tracker connection (``pm_connection``) or a native project. Each
:class:`BoardRoute` belongs to exactly one of them; its targets reference
``repository_connection`` rows, never repository names, so a rename or another
host cannot send an item elsewhere.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from scf_db.base import ScfModel, WorkspaceScopedModel, json_type


class BoardRoute(WorkspaceScopedModel):
    """One rule of a board: items its ``match`` takes go to its targets."""

    __tablename__ = "board_route"
    __table_args__ = (
        CheckConstraint(
            "(pm_connection_id IS NULL) <> (project_id IS NULL)", name="ck_board_route_one_board"
        ),
        Index("ix_board_route_pm_connection", "pm_connection_id"),
        Index("ix_board_route_project", "project_id"),
    )

    pm_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("pm_connection.id", ondelete="CASCADE"), nullable=True
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("project.id", ondelete="CASCADE"), nullable=True
    )
    #: Lower is tried first; the board's default route has an empty match and the largest.
    priority: Mapped[int] = mapped_column(Integer, nullable=False)
    match: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)

    targets: Mapped[list[BoardRouteTarget]] = relationship(
        cascade="all, delete-orphan", order_by="BoardRouteTarget.position", lazy="selectin"
    )


class BoardRouteTarget(ScfModel):
    """A repository connection a route sends items to (scoped through its route)."""

    __tablename__ = "board_route_target"
    __table_args__ = (Index("ix_board_route_target_route", "route_id"),)

    route_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("board_route.id", ondelete="CASCADE"), nullable=False
    )
    repository_connection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("repository_connection.id"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # primary | secondary
    base_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)


__all__ = ["BoardRoute", "BoardRouteTarget"]
