"""``feature_flag``: a workspace's flags, each optionally bound to the change it shipped (#225).

A flag holds a key, an on/off state and a percentage rollout, nothing else: it is
not a configuration store. The change is named by repository and landed commit,
the identity the integration queue records (#195). ``state_changed_at`` moves only
when the state or the rollout changes, so the stale report reads flags nobody has
turned since.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import WorkspaceScopedModel


class FeatureFlag(WorkspaceScopedModel):
    """One feature flag of a workspace."""

    __tablename__ = "feature_flag"
    __table_args__ = (UniqueConstraint("workspace_id", "key", name="uq_feature_flag_key"),)

    key: Mapped[str] = mapped_column(String(128), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    rollout_percent: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    change_repository: Mapped[str | None] = mapped_column(String(255), nullable=True)
    change_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


__all__ = ["FeatureFlag"]
