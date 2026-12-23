"""world_auto_accept, and world_proposal.reversed_at: accept easy suggestions (#767).

The switch is off without a row, and this adds none.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

revision = "0127_world_auto_accept"
down_revision = "0126_cached_token_prices"
branch_labels = None
depends_on = None

_TABLE = "world_auto_accept"


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("world_proposal")
    return "reversed_at" in {column["name"] for column in columns}


def upgrade() -> None:
    # On a fresh database an earlier revision already created both from the metadata.
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        Base.metadata.tables[_TABLE].create(op.get_bind())
    if not _has_column():
        op.add_column(
            "world_proposal", sa.Column("reversed_at", sa.DateTime(timezone=True), nullable=True)
        )


def downgrade() -> None:
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
    if _has_column():
        op.drop_column("world_proposal", "reversed_at")
