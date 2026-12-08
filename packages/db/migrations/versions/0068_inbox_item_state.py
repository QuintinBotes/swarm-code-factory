"""inbox_item_state: a member's done or dismissed mark on an inbox item (#389)

Adds ``inbox_item_state``, workspace-scoped, unique per workspace, member and item.
The inbox's items are read from the existing tables; only this mark is stored.

Idempotent like 0054: the baseline is metadata-driven, so on a fresh chain the
table already exists and ``upgrade`` changes nothing.

Revision ID: 0068_inbox_item_state
Revises: 0067_integration_queue_native
Create Date: 2026-12-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0068_inbox_item_state"
down_revision: str | None = "0067_integration_queue_native"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "inbox_item_state"


def upgrade() -> None:
    if _TABLE not in sa.inspect(op.get_bind()).get_table_names():
        Base.metadata.create_all(bind=op.get_bind(), tables=[Base.metadata.tables[_TABLE]])


def downgrade() -> None:
    if _TABLE in sa.inspect(op.get_bind()).get_table_names():
        Base.metadata.drop_all(bind=op.get_bind(), tables=[Base.metadata.tables[_TABLE]])
