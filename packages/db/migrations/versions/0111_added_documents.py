"""world_document: what people and programs add by hand (#777)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0111_added_documents"
down_revision = "0118_world_vocabulary_import"
branch_labels = None
depends_on = None

_TABLE = "world_document"
_COLUMNS = {
    "title": sa.String(255),
    "added_by": sa.String(255),
    "index_state": sa.String(16),
    "index_error": sa.Text(),
}


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    # On a fresh database an earlier revision already created these from the metadata.
    present = _columns()
    for name, kind in _COLUMNS.items():
        if name not in present:
            op.add_column(_TABLE, sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    present = _columns()
    with op.batch_alter_table(_TABLE) as batch:
        for name in _COLUMNS:
            if name in present:
                batch.drop_column(name)
