"""knowledge_upload: files a person added that wait to be read (#784).

And ``knowledge_source.refused_files``: those of a sync that can't be read.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base, json_type

revision = "0121_knowledge_upload"
down_revision = "0123_workspace_retention"
branch_labels = None
depends_on = None

_TABLE = "knowledge_upload"
_SOURCE, _COLUMN = "knowledge_source", "refused_files"


def upgrade() -> None:
    # On a fresh database an earlier revision already created it from the metadata.
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        Base.metadata.tables[_TABLE].create(op.get_bind())
    if _COLUMN not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_SOURCE)}:
        op.add_column(_SOURCE, sa.Column(_COLUMN, json_type(), nullable=True))


def downgrade() -> None:
    op.drop_column(_SOURCE, _COLUMN)
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
