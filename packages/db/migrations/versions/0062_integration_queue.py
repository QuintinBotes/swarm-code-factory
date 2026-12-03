"""integration_queue_entry: SCF's own queue of automatic integrations (#195)

Adds ``integration_queue_entry``: one row per eligible change handed to the
queue, keyed by repository and target branch; the worker integrates one entry
per key at a time, in arrival order.

Idempotent like 0056: the baseline is metadata-driven, so on a fresh chain the
table already exists and ``upgrade`` changes nothing.

Revision ID: 0062_integration_queue
Revises: 0061_change_outcome_merge_commit
Create Date: 2026-12-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0062_integration_queue"
down_revision: str | None = "0061_change_outcome_merge_commit"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "integration_queue_entry"


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if _TABLE not in _existing_tables():
        Base.metadata.create_all(bind=op.get_bind(), tables=[Base.metadata.tables[_TABLE]])


def downgrade() -> None:
    if _TABLE in _existing_tables():
        Base.metadata.drop_all(bind=op.get_bind(), tables=[Base.metadata.tables[_TABLE]])
