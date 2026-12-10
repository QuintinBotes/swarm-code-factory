"""world_document versions: deleting a document, and facts it no longer states (#761)

Adds ``world_document.deleted_at`` and ``deleted_by``, and the reason ``unstated``. No
existing row is rewritten.

Idempotent like 0086: a fresh chain's metadata-driven baseline already has them.

Revision ID: 0087_world_document_versions
Revises: 0086_world_removal
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0087_world_document_versions"
down_revision: str | None = "0086_world_removal"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "world_document"
_CHECK = "ck_world_fact_world_fact_tombstone_pair"
_REASONS = "'superseded','retracted','underived','source_deleted','merged_away','removed'"


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns(_TABLE)
    return "deleted_at" in {c["name"] for c in columns}


def _set_reasons(reasons: str) -> None:
    with op.batch_alter_table("world_fact") as batch_op:
        batch_op.drop_constraint(op.f(_CHECK), type_="check")
        batch_op.create_check_constraint(
            op.f(_CHECK),
            "(invalidated_at IS NULL AND invalidated_reason IS NULL) "
            "OR (invalidated_at IS NOT NULL AND invalidated_reason IS NOT NULL "
            f"AND invalidated_reason IN ({reasons}))",
        )


def upgrade() -> None:
    if not _has_column():
        op.add_column(_TABLE, sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
        op.add_column(_TABLE, sa.Column("deleted_by", sa.String(255), nullable=True))
        _set_reasons(f"{_REASONS},'unstated'")


def downgrade() -> None:
    postgres = op.get_bind().dialect.name == "postgresql"
    if postgres:  # its guard lets nothing change a fact that has ended
        op.execute("ALTER TABLE world_fact DISABLE TRIGGER world_fact_tombstone")
    op.execute(
        "UPDATE world_fact SET invalidated_reason = 'retracted' "
        "WHERE invalidated_reason = 'unstated'"
    )
    if postgres:
        op.execute("ALTER TABLE world_fact ENABLE TRIGGER world_fact_tombstone")
    _set_reasons(_REASONS)
    with op.batch_alter_table(_TABLE) as batch_op:
        batch_op.drop_column("deleted_by")
        batch_op.drop_column("deleted_at")
