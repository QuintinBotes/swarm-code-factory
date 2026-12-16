"""One repair item on the landed change, and the original change on its repairs."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from scf_db.base import json_type

revision = "0095_repair_items"
down_revision = "0094_repository_autonomy"
branch_labels = None
depends_on = None

_TABLE = "change_outcome"


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    # On a fresh database 0054 already created these from the metadata.
    columns = _columns()
    if "repair_item" not in columns:
        op.add_column(_TABLE, sa.Column("repair_item", json_type(), nullable=True))
    if "original_change_id" not in columns:
        op.add_column(_TABLE, sa.Column("original_change_id", sa.Uuid(), nullable=True))


def downgrade() -> None:
    columns = _columns()
    with op.batch_alter_table(_TABLE) as batch:
        for name in ("original_change_id", "repair_item"):
            if name in columns:
                batch.drop_column(name)
