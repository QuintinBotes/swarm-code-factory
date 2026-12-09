"""knowledge_sync_run.files_skipped: why a sync left files out (#588)

Adds two nullable JSON columns: ``files_skipped`` (files left out, counted per
reason) and ``files_skipped_sample`` (a bounded sample of them, as
``"<path> (<reason>)"``). A run recorded before this revision leaves both ``NULL``.

Idempotent like 0076: ``upgrade`` adds a column only when missing (a fresh chain's
metadata-driven baseline already has it); ``downgrade`` drops it only when present.

Revision ID: 0079_sync_run_files_skipped
Revises: 0078_incident_deployment_link
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from scf_db.base import json_type

# revision identifiers, used by Alembic.
revision: str = "0079_sync_run_files_skipped"
down_revision: str | None = "0078_incident_deployment_link"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "knowledge_sync_run"
_COLUMNS = ("files_skipped", "files_skipped_sample")


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    existing = _columns()
    for column in _COLUMNS:
        if column not in existing:
            op.add_column(_TABLE, sa.Column(column, json_type(), nullable=True))


def downgrade() -> None:
    existing = _columns()
    with op.batch_alter_table(_TABLE) as batch_op:
        for column in _COLUMNS:
            if column in existing:
                batch_op.drop_column(column)
