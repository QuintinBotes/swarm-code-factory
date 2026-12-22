"""External runners and the runs parked for them (#208, spec L seam 5)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import WorkspaceScopedModel


class ExternalRunner(WorkspaceScopedModel):
    """A program outside SCF that one person registered to execute runs.

    Its ``id`` is the ``<uuid>`` of the observer ``runner:<uuid>`` (ADR-0022).
    """

    __tablename__ = "external_runner"

    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)


class ExternalRun(WorkspaceScopedModel):
    """An agent run parked for an external runner, and its one lease.

    A run with this row never reaches SCF's worker. ``runner_id`` is empty while the run
    is parked and is set once, so no run is leased twice; ``ended_at`` is set once, by the
    result or by the end of the lease. Only the token's SHA-256 is kept.
    """

    __tablename__ = "external_run"
    __table_args__ = (
        Index("uq_external_run_agent_run", "agent_run_id", unique=True),
        Index("ix_external_run_open", "ended_at", "expires_at"),
    )

    agent_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_run.id", ondelete="CASCADE"), nullable=False
    )
    #: The person who started the run.
    started_by: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    runner_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("external_runner.id", ondelete="CASCADE"), nullable=True
    )
    token_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
