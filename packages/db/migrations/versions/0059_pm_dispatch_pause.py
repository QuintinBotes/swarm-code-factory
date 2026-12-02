"""pm_dispatch_pause: issue dispatch paused for a workspace (#393)

Adds ``pm_dispatch_pause``: at most one row per workspace, set when a run finds
the model provider out of credit or quota, deleted when a person resumes.

Idempotent like 0056: the baseline is metadata-driven, so on a fresh chain the
table may already exist and ``upgrade`` changes nothing.

Revision ID: 0059_pm_dispatch_pause
Revises: 0058_pm_dispatch_queue
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0059_pm_dispatch_pause"
down_revision: str | None = "0058_pm_dispatch_queue"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "pm_dispatch_pause"


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if _TABLE not in _existing_tables():
        Base.metadata.create_all(bind=op.get_bind(), tables=[Base.metadata.tables[_TABLE]])


def downgrade() -> None:
    if _TABLE in _existing_tables():
        Base.metadata.drop_all(bind=op.get_bind(), tables=[Base.metadata.tables[_TABLE]])
