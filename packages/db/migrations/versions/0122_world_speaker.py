"""world_speaker: the names people give to the speakers of a recording (#785)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

revision = "0122_world_speaker"
down_revision = "0121_knowledge_upload"
branch_labels = None
depends_on = None

_TABLE = "world_speaker"


def upgrade() -> None:
    # On a fresh database an earlier revision already created it from the metadata.
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        Base.metadata.tables[_TABLE].create(op.get_bind())


def downgrade() -> None:
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
