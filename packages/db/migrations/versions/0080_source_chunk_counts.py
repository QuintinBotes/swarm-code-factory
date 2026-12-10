"""knowledge_source: the chunk and file counts of its last sync (#675)

``GET /knowledge/sources`` counted every chunk on each load. Four columns hold
what a sync stores when it ends: ``chunk_count``, ``embedded_chunk_count``,
``file_count`` (distinct paths) and ``newest_chunk_at``. The upgrade counts the
existing chunks once.

Idempotent like 0079: ``upgrade`` adds a column only when missing (a fresh chain's
metadata-driven baseline already has it); ``downgrade`` drops it only when present.

Revision ID: 0080_source_chunk_counts
Revises: 0079_sync_run_files_skipped
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0080_source_chunk_counts"
down_revision: str | None = "0079_sync_run_files_skipped"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "knowledge_source"
_COUNTS = ("chunk_count", "embedded_chunk_count", "file_count")
_NEWEST = "newest_chunk_at"


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    existing = _columns()
    for column in _COUNTS:
        if column not in existing:
            op.add_column(
                _TABLE,
                sa.Column(column, sa.Integer(), server_default=sa.text("0"), nullable=False),
            )
    if _NEWEST not in existing:
        op.add_column(_TABLE, sa.Column(_NEWEST, sa.DateTime(timezone=True), nullable=True))
    bind = op.get_bind()
    counted = bind.execute(
        sa.text(
            "SELECT knowledge_source_id AS source_id, count(*) AS chunks, "
            "count(embedding) AS embedded, count(DISTINCT path) AS files, "
            "max(created_at) AS newest FROM retrieval_chunk GROUP BY knowledge_source_id"
        )
    ).all()
    if counted:
        bind.execute(
            sa.text(
                "UPDATE knowledge_source SET chunk_count = :chunks, "
                "embedded_chunk_count = :embedded, file_count = :files, "
                "newest_chunk_at = :newest WHERE id = :source_id"
            ),
            [dict(row._mapping) for row in counted],
        )


def downgrade() -> None:
    existing = _columns()
    with op.batch_alter_table(_TABLE) as batch_op:
        for column in (*_COUNTS, _NEWEST):
            if column in existing:
                batch_op.drop_column(column)
