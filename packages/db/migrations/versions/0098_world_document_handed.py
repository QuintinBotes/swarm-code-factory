"""What came with a document handed in to be read in the background (#932)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from scf_db.base import json_type

revision = "0098_world_document_handed"
down_revision = "0097_source_synced_commit"
branch_labels = None
depends_on = None

_TABLE = "world_document"
_COLUMN = "handed"


def _present() -> bool:
    return _COLUMN in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    # On a fresh database the baseline already created it from the metadata.
    if not _present():
        op.add_column(_TABLE, sa.Column(_COLUMN, json_type(), nullable=True))


def downgrade() -> None:
    if _present():
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column(_COLUMN)
