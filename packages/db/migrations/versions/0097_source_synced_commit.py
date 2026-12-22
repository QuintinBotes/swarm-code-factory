"""The commit a repository source's index matches (#948)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0097_source_synced_commit"
down_revision = "0096_repair_items"
branch_labels = None
depends_on = None

_TABLE = "knowledge_source"
_COLUMN = "last_synced_commit"


def _present() -> bool:
    return _COLUMN in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    # On a fresh database the baseline already created it from the metadata.
    if not _present():
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(64), nullable=True))


def downgrade() -> None:
    if _present():
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column(_COLUMN)
