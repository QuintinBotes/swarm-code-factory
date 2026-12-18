"""world_class.parent_keys: a kind of thing may have several parents (#754)

Replaces ``parent_key`` with a JSON list. The upgrade carries a parent over as a list of
one; the downgrade keeps a kind's first parent.

Idempotent like 0079: ``upgrade`` adds a column only when missing (a fresh chain's
metadata-driven baseline already has it); ``downgrade`` drops it only when present.

Revision ID: 0081_world_class_parents
Revises: 0080_source_chunk_counts
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from scf_db.base import json_type

# revision identifiers, used by Alembic.
revision: str = "0081_world_class_parents"
down_revision: str | None = "0080_source_chunk_counts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = sa.table(
    "world_class",
    sa.column("id", sa.Uuid()),
    sa.column("parent_key", sa.String()),
    sa.column("parent_keys", json_type()),
)


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE.name)}


def upgrade() -> None:
    existing = _columns()
    if "parent_keys" not in existing:
        op.add_column(
            _TABLE.name,
            sa.Column(
                "parent_keys", json_type(), server_default=sa.text("'[]'"), nullable=False
            ),
        )
    if "parent_key" in existing:
        bind = op.get_bind()
        for row in bind.execute(
            sa.select(_TABLE.c.id, _TABLE.c.parent_key).where(_TABLE.c.parent_key.is_not(None))
        ).all():
            bind.execute(
                sa.update(_TABLE)
                .where(_TABLE.c.id == row.id)
                .values(parent_keys=[row.parent_key])
            )
        with op.batch_alter_table(_TABLE.name) as batch_op:
            batch_op.drop_column("parent_key")


def downgrade() -> None:
    existing = _columns()
    if "parent_key" not in existing:
        op.add_column(_TABLE.name, sa.Column("parent_key", sa.String(length=40), nullable=True))
    if "parent_keys" in existing:
        bind = op.get_bind()
        for row in bind.execute(sa.select(_TABLE.c.id, _TABLE.c.parent_keys)).all():
            if row.parent_keys:
                bind.execute(
                    sa.update(_TABLE)
                    .where(_TABLE.c.id == row.id)
                    .values(parent_key=row.parent_keys[0])
                )
        with op.batch_alter_table(_TABLE.name) as batch_op:
            batch_op.drop_column("parent_keys")
