"""Background tasks that failed for good, kept until an admin retries or discards them (#950).

The worker's ``task_failure`` handler writes a row once a task has no retry left. The
arguments and the error are redacted before they are stored. The same task failing again
with the same arguments counts on its open row, so a periodic task that fails every
minute is one row.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import ScfModel, json_type


class FailedTask(ScfModel):
    """One failed task and what an admin did about it."""

    __tablename__ = "failed_task"
    __table_args__ = (
        CheckConstraint("state IN ('open', 'retried', 'discarded')", name="state"),
        Index(
            "uq_failed_task_open",
            "fingerprint",
            unique=True,
            postgresql_where=text("state = 'open'"),
            sqlite_where=text("state = 'open'"),
        ),
    )

    #: ``None`` for a task of the whole deployment, or one whose workspace is not known.
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    task_name: Mapped[str] = mapped_column(String(255), nullable=False)
    #: Celery's id of the last failure.
    task_id: Mapped[str] = mapped_column(String(255), nullable=False)
    #: What makes two failures the same: workspace, task and redacted arguments.
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    #: ``{"args": [...], "kwargs": {...}}``, redacted; ``None`` when too large to keep.
    arguments: Mapped[dict[str, Any] | None] = mapped_column(json_type(), nullable=True)
    #: Whether redaction removed something, so the task cannot be sent again as it was.
    redacted: Mapped[bool] = mapped_column(nullable=False, default=False)
    error: Mapped[str] = mapped_column(Text, nullable=False)
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    first_failed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_failed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)


__all__ = ["FailedTask"]
