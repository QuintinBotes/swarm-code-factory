"""world_decision_due and world_decision.key: a spec approval's facts, recorded once (#775)

Idempotent like 0044: adds only what is missing.

Revision ID: 0117_world_decision_due
Revises: 0120_world_table_link
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0117_world_decision_due"
down_revision: str | None = "0120_world_table_link"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "world_decision_due"
_UNIQUE = "uq_world_decision_key"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(_TABLE):
        Base.metadata.tables[_TABLE].create(op.get_bind())
    if "key" not in {c["name"] for c in inspector.get_columns("world_decision")}:
        with op.batch_alter_table("world_decision") as batch:
            batch.add_column(sa.Column("key", sa.String(128), nullable=True))
            batch.create_unique_constraint(_UNIQUE, ["workspace_id", "key"])


def downgrade() -> None:
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("world_decision")}
    if "key" in columns:
        with op.batch_alter_table("world_decision") as batch:
            batch.drop_constraint(_UNIQUE, type_="unique")
            batch.drop_column("key")
