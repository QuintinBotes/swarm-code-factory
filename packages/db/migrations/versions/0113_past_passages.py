"""retrieval_chunk_past and knowledge_source.history_from: searching at a past date (#781)

Keeping passages begins with this revision, so every source that is there now can be
searched from this moment on.

Idempotent like 0093: creates only what is missing.

Revision ID: 0113_past_passages
Revises: 0104_external_run_delivery
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0113_past_passages"
down_revision: str | None = "0104_external_run_delivery"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "retrieval_chunk_past"


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("knowledge_source")
    return "history_from" in {c["name"] for c in columns}


def upgrade() -> None:
    if not _has_column():
        op.add_column(
            "knowledge_source",
            sa.Column("history_from", sa.DateTime(timezone=True), nullable=True),
        )
        op.execute("UPDATE knowledge_source SET history_from = CURRENT_TIMESTAMP")
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        Base.metadata.tables[_TABLE].create(op.get_bind())


def downgrade() -> None:
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
    if _has_column():
        with op.batch_alter_table("knowledge_source") as batch:
            batch.drop_column("history_from")
