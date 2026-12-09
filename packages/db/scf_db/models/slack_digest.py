"""The daily Slack digest: a workspace's setting and the record of each day's post (#395).

``slack_digest_setting`` is one row per workspace: whether the digest is on, the
channel, and the local time and time zone after which it posts. ``slack_digest_delivery``
is one row per workspace and local day, unique on both, so a second beat process
or a restarted worker cannot post the same day twice: whoever inserts the row (or
moves a ``failed`` row back to ``sending``) is the only one that posts.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import WorkspaceScopedModel

#: ``slack_digest_delivery.status`` values.
DIGEST_SENDING = "sending"
DIGEST_SENT = "sent"
DIGEST_FAILED = "failed"


class SlackDigestSetting(WorkspaceScopedModel):
    """When and where a workspace's daily digest posts."""

    __tablename__ = "slack_digest_setting"
    __table_args__ = (UniqueConstraint("workspace_id", name="uq_slack_digest_setting_workspace"),)

    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    channel: Mapped[str] = mapped_column(String(255), nullable=False)
    #: ``HH:MM`` on a 24-hour clock, in ``timezone``.
    local_time: Mapped[str] = mapped_column(String(5), nullable=False)
    #: An IANA time zone name, such as ``Europe/Amsterdam``.
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)


class SlackDigestDelivery(WorkspaceScopedModel):
    """One workspace's digest for one local day: claimed, posted, or failed."""

    __tablename__ = "slack_digest_delivery"
    __table_args__ = (
        UniqueConstraint("workspace_id", "local_date", name="uq_slack_digest_delivery_day"),
    )

    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    #: ``sending`` | ``sent`` | ``failed``. Only ``failed`` is tried again.
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    slack_ts: Mapped[str | None] = mapped_column(String(64), nullable=True)


__all__ = [
    "DIGEST_FAILED",
    "DIGEST_SENDING",
    "DIGEST_SENT",
    "SlackDigestDelivery",
    "SlackDigestSetting",
]
