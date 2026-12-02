"""pm_dispatch_queue_entry: labelled issues waiting for a dispatch slot (#386)

Adds ``pm_dispatch_queue_entry``: one row per labelled issue that found its PM
connection at ``max_active_runs``. The worker starts the next entry, by priority
then age, when a dispatched run ends.

Idempotent like 0056: the baseline is metadata-driven, so on a fresh chain the
table may already exist and ``upgrade`` changes nothing.

Revision ID: 0057_pm_dispatch_queue
Revises: 0056_held_automation_action
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0057_pm_dispatch_queue"
down_revision: str | None = "0056_held_automation_action"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "pm_dispatch_queue_entry"


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if _TABLE not in _existing_tables():
        Base.metadata.create_all(bind=op.get_bind(), tables=[Base.metadata.tables[_TABLE]])


def downgrade() -> None:
    if _TABLE in _existing_tables():
        Base.metadata.drop_all(bind=op.get_bind(), tables=[Base.metadata.tables[_TABLE]])
