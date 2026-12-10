"""Rename the columns named after forge to scf (#595)

``pm_task_link.forge_task_id`` -> ``scf_task_id``, ``pm_task_link.forge_version_at_sync``
-> ``scf_version_at_sync`` and ``benchmark_submission.forge_version`` -> ``scf_version``.
A rename keeps every value, index, constraint and foreign key.

Idempotent like 0079: a column is renamed only while it has its old name (a fresh
chain's metadata-driven baseline already creates the new one). ``downgrade`` renames
back.

``marketplace_listing_version.min_forge_version`` keeps its name: it mirrors the
manifest field of signed packages and registry indexes.

Revision ID: 0080_scf_column_names
Revises: 0079_sync_run_files_skipped
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0080_scf_column_names"
down_revision: str | None = "0079_sync_run_files_skipped"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: (table, name before, name after)
RENAMES = (
    ("pm_task_link", "forge_task_id", "scf_task_id"),
    ("pm_task_link", "forge_version_at_sync", "scf_version_at_sync"),
    ("benchmark_submission", "forge_version", "scf_version"),
)


def _rename(pairs: Sequence[tuple[str, str, str]]) -> None:
    for table, old, new in pairs:
        columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
        if old in columns and new not in columns:
            with op.batch_alter_table(table) as batch_op:
                batch_op.alter_column(old, new_column_name=new)


def upgrade() -> None:
    _rename(RENAMES)


def downgrade() -> None:
    _rename([(table, new, old) for table, old, new in RENAMES])
