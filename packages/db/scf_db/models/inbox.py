"""One person's state for an inbox item (#389).

The inbox gathers what waits on a person from the tables that already record it
(approval requests, workflow and agent runs, run interventions); nothing is copied.
Only a member's ``done`` or ``dismissed`` mark on an item is stored, keyed by the
item's id, which is derived from its source so it survives a re-read.
"""

from __future__ import annotations

import uuid

from sqlalchemy import Index, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from scf_db.base import WorkspaceScopedModel

__all__ = ["InboxItemState"]


class InboxItemState(WorkspaceScopedModel):
    """A member's mark on one inbox item; an item without one is open."""

    __tablename__ = "inbox_item_state"
    __table_args__ = (
        Index("uq_inbox_item_state_member_item", "workspace_id", "user_id", "item_id", unique=True),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    #: The item's id, e.g. ``approval:<id>`` or ``review:<id>``.
    item_id: Mapped[str] = mapped_column(String(255), nullable=False)
    #: ``done`` | ``dismissed`` | ``open`` (a mark taken back).
    state: Mapped[str] = mapped_column(String(16), nullable=False)
