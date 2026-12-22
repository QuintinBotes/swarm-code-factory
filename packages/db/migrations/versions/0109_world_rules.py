"""world_rules: people's own rules (#770)

Adds ``world_rule``, and room in a proof for a rule's key. Idempotent like 0107: a fresh
chain's metadata-driven baseline already has both.

Revision ID: 0109_world_rules
Revises: 0108_world_values
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0109_world_rules"
down_revision: str | None = "0108_world_values"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "world_rule"


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        Base.metadata.create_all(bind=bind, tables=[Base.metadata.tables[_TABLE]])
    if bind.dialect.name == "postgresql":  # SQLite holds no text to a length
        op.alter_column("world_derivation", "rule", type_=sa.String(64))


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_table(_TABLE)
    # The wider column stays: proofs are append-only, and one may name a person's rule.
