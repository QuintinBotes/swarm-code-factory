"""Delivered changes sampled for a person's audit (#403).

One row per workflow run selected when it was marked ready for a person: by a hash
of its id against the workspace's ``audit_sample_rate``, or because a shadow-mode
gate would have blocked it (#194). The row keeps what each gate decided at that
moment, so later outcomes cannot change the sample, and the person's verdict once
recorded. No agent-facing surface reads it.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import WorkspaceScopedModel, json_type

#: Why a run was selected.
AUDIT_SAMPLED = "sampled"
AUDIT_SHADOW_BLOCK = "shadow_block"


class ChangeAudit(WorkspaceScopedModel):
    """One delivered change selected for a person's audit, and their verdict."""

    __tablename__ = "change_audit"
    __table_args__ = (Index("ix_change_audit_workspace_created", "workspace_id", "created_at"),)

    workflow_run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("workflow_run.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    #: ``sampled`` or ``shadow_block``.
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    #: The criterion ids the person judges, from the builder's run.
    criteria: Mapped[list[Any]] = mapped_column(json_type(), default=list, nullable=False)
    #: Per gate that ran: ``{"passed": bool, "failed_before": bool}`` at selection.
    gates: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)
    #: Criterion id to ``met``, ``not_met`` or ``cannot_tell``, once audited.
    verdicts: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)
    would_accept: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The auditing person; no FK, like ``held_automation_action.released_by``.
    audited_by: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    audited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


__all__ = ["AUDIT_SAMPLED", "AUDIT_SHADOW_BLOCK", "ChangeAudit"]
