"""world_opinion: a second opinion on each suggestion, recorded before it is decided (#766)

Append-only: a removal may blank its reason, once. No existing row changes.

Idempotent like 0107: ``upgrade`` creates the table only when it is missing.

Revision ID: 0110_world_opinion
Revises: 0109_world_rules
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0110_world_opinion"
down_revision: str | None = "0109_world_rules"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "world_opinion"


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        Base.metadata.create_all(bind=bind, tables=[Base.metadata.tables[_TABLE]])


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_table(_TABLE)
