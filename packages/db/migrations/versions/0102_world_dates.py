"""world_dates: a document's own date, and the day a fact was known true on (#764)

Nullable or defaulted columns only: no existing fact is rewritten, and those recorded
before read as they did. On Postgres ``world_fact``'s guard is made again, so that a
removal blanks the new columns too.

Idempotent like 0090: a fresh chain's metadata-driven baseline already has the columns.

Revision ID: 0102_world_dates
Revises: 0105_external_runner_opt_in
Create Date: 2026-12-22
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from scf_db.models.world import REMOVAL_BLANKS, world_guard_trigger_sql

# revision identifiers, used by Alembic.
revision: str = "0102_world_dates"
down_revision: str | None = "0105_external_runner_opt_in"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _columns() -> dict[str, list[sa.Column[object]]]:
    return {
        "world_fact": [
            sa.Column("known_on", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "known_on_precision", sa.String(16), nullable=False, server_default="unknown"
            ),
        ],
        "world_document": [
            sa.Column("doc_date", sa.DateTime(timezone=True), nullable=True),
            sa.Column("doc_date_precision", sa.String(16), nullable=True),
            sa.Column("doc_date_words", sa.String(64), nullable=True),
        ],
    }


def _there(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table, columns in _columns().items():
        there = _there(table)
        for column in columns:
            if column.name not in there:
                op.add_column(table, column)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS world_fact_tombstone ON world_fact")
        op.execute(sa.DDL(world_guard_trigger_sql("world_fact")))


def downgrade() -> None:
    postgres = op.get_bind().dialect.name == "postgresql"
    if postgres:
        op.execute("DROP TRIGGER IF EXISTS world_fact_tombstone ON world_fact")
    for table, columns in _columns().items():
        with op.batch_alter_table(table) as batch_op:
            for column in columns:
                batch_op.drop_column(column.name)
    if postgres:
        there = _there("world_fact")
        blanks = {
            name: blank for name, blank in REMOVAL_BLANKS["world_fact"].items() if name in there
        }
        op.execute(
            "CREATE TRIGGER world_fact_tombstone BEFORE UPDATE OR DELETE ON world_fact "
            f"FOR EACH ROW EXECUTE FUNCTION forge_world_fact_guard('{json.dumps(blanks)}')"
        )
