"""External runners and the runs parked for them (#208, spec L seam 5)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import WorkspaceScopedModel, json_type


class ExternalRunner(WorkspaceScopedModel):
    """A program outside SCF that one person registered to execute runs.

    Its ``id`` is the ``<uuid>`` of the observer ``runner:<uuid>`` (ADR-0022).
    """

    __tablename__ = "external_runner"

    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    #: Set when its owner removed it: it leases nothing more and its leases are void.
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ExternalRunnerOptIn(WorkspaceScopedModel):
    """Whether a workspace allows external runners (#263); no row counts as no.

    The audit chain says who changed it and when.
    """

    __tablename__ = "external_runner_opt_in"
    __table_args__ = (Index("uq_external_runner_opt_in_workspace", "workspace_id", unique=True),)

    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: A run may go to any registered runner of the workspace, not only its starter's.
    any_runner: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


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
    #: The repository target (#261); a run that has one is leased once the worker resolved
    #: ``base_commit`` from SCF's own mirror.
    repo: Mapped[str | None] = mapped_column(String(255), nullable=True)
    base_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    base_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: The one branch the runner's bundle may carry.
    branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: The runner's result and git bundle, waiting for close-out, which empties ``bundle``.
    result: Mapped[dict[str, Any] | None] = mapped_column(json_type(), nullable=True)
    bundle: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True, deferred=True)
    #: The request that ended the lease, so that a repeat of it is told apart from another.
    result_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    closing_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    close_attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
