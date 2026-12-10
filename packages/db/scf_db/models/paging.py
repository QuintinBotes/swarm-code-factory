"""Pages to a person: a workspace's setting and the pages it raised (#625).

``paging_setting`` is one row per workspace: whether it pages and the Slack channel.
``page`` is the outbox: :func:`scf_db.paging.raise_page` adds a row with the change that
needs a person, and the worker's ``paging.deliver`` task sends it.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import WorkspaceScopedModel


class PagingSetting(WorkspaceScopedModel):
    """Where a workspace's pages go."""

    __tablename__ = "paging_setting"
    __table_args__ = (UniqueConstraint("workspace_id", name="uq_paging_setting_workspace"),)

    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    channel: Mapped[str] = mapped_column(String(255), nullable=False)


class Page(WorkspaceScopedModel):
    """One thing a workspace's people must hear of now."""

    __tablename__ = "page"
    __table_args__ = (
        UniqueConstraint("workspace_id", "key", name="uq_page_workspace_key"),
        Index("ix_page_next_at", "next_at"),
    )

    #: A :class:`~scf_contracts.exception_reasons.ExceptionReason` that pages.
    reason: Mapped[str] = mapped_column(String(48), nullable=False)
    #: What it is about, as ``run:<id>:…``; the same thing pages once.
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    #: Where to look, as a path in the web app.
    link: Mapped[str] = mapped_column(String(255), nullable=False)
    #: When it is next tried; ``None`` once it was sent or given up on.
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


__all__ = ["Page", "PagingSetting"]
