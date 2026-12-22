"""world_vocabulary_import, and which import added a kind or a relation (#787)

Adds the table, and ``import_id`` on ``world_class`` and ``world_relation``. It is empty on
every row there is.

Idempotent like 0089: ``upgrade`` adds only what is missing (a fresh chain's
metadata-driven baseline already has it all).

Revision ID: 0118_world_vocabulary_import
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
revision: str = "0118_world_vocabulary_import"
down_revision: str | None = "0104_external_run_delivery"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "world_vocabulary_import"


def _has_column(table: str) -> bool:
    return any(c["name"] == "import_id" for c in sa.inspect(op.get_bind()).get_columns(table))


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        Base.metadata.create_all(bind=op.get_bind(), tables=[Base.metadata.tables[_TABLE]])
    for table in ("world_class", "world_relation"):
        if not _has_column(table):
            with op.batch_alter_table(table) as batch:
                batch.add_column(sa.Column("import_id", sa.Uuid(), nullable=True))
                batch.create_foreign_key(
                    f"fk_{table}_import_id_{_TABLE}",
                    _TABLE,
                    ["import_id"],
                    ["id"],
                    ondelete="SET NULL",
                )


def downgrade() -> None:
    for table in ("world_relation", "world_class"):
        if _has_column(table):
            with op.batch_alter_table(table) as batch:
                batch.drop_constraint(f"fk_{table}_import_id_{_TABLE}", type_="foreignkey")
                batch.drop_column("import_id")
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_table(_TABLE)
