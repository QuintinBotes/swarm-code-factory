"""external_runner.removed_at, external_run.result_sha256: remove a runner, repeat a result.

A removed runner keeps its row: its runs name it, and deleting it would delete their leases.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0129_runner_removal"
down_revision = "0128_world_fact_reasons"
branch_labels = None
depends_on = None


def _new_columns() -> list[tuple[str, sa.Column]]:
    return [
        ("external_runner", sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True)),
        ("external_run", sa.Column("result_sha256", sa.String(64), nullable=True)),
    ]


def _has(table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table, column in _new_columns():  # a new database is created with them
        if not _has(table, column.name):
            op.add_column(table, column)


def downgrade() -> None:
    for table, column in _new_columns():
        if _has(table, column.name):
            op.drop_column(table, column.name)
