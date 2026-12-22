"""world_values: what a relation's values are, and what a fact's value means (#769)

Nullable or defaulted columns only: every relation there is stays one of text, and every
fact there is keeps reading as its words. On Postgres ``world_fact``'s guard is made again,
so that a removal blanks the new column too.

Idempotent like 0102: a fresh chain's metadata-driven baseline already has the columns.

Revision ID: 0108_world_values
Revises: 0107_world_entity_vector
Create Date: 2026-12-22
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from scf_db.base import json_type
from scf_db.models.world import REMOVAL_BLANKS, world_guard_trigger_sql

# revision identifiers, used by Alembic.
revision: str = "0108_world_values"
down_revision: str | None = "0107_world_entity_vector"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _columns() -> dict[str, list[sa.Column[object]]]:
    return {
        "world_relation": [
            sa.Column("value_type", sa.String(16), nullable=False, server_default="text"),
            sa.Column("value_unit", sa.String(40), nullable=True),
            sa.Column("value_choices", json_type(), nullable=False, server_default="[]"),
        ],
        "world_fact": [sa.Column("value_norm", json_type(), nullable=True)],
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
            name: blank
            for name, blank in REMOVAL_BLANKS["world_fact"].items()
            if name in there
        }
        op.execute(
            "CREATE TRIGGER world_fact_tombstone BEFORE UPDATE OR DELETE ON world_fact "
            f"FOR EACH ROW EXECUTE FUNCTION forge_world_fact_guard('{json.dumps(blanks)}')"
        )
