"""failed_task: background tasks that failed for good (#950)

Idempotent like 0092: the baseline is metadata-driven, so on a fresh chain the table
already exists and ``upgrade`` changes nothing.

Revision ID: 0114_failed_task
Revises: 0113_past_passages
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

revision = "0114_failed_task"
down_revision = "0113_past_passages"
branch_labels = None
depends_on = None

_TABLE = Base.metadata.tables["failed_task"]


def upgrade() -> None:
    _TABLE.create(op.get_bind(), checkfirst=True)


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(_TABLE.name):
        _TABLE.drop(op.get_bind())
