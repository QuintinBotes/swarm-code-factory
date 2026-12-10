"""factory_pause and factory_stop: stop the factory and record who did (#610)

Adds ``factory_pause`` (a workspace, or one of its repositories, is paused) and
``factory_stop`` (every workspace is stopped).

Idempotent like 0077: the baseline is metadata-driven, so on a fresh chain the
tables already exist and ``upgrade`` changes nothing.

Revision ID: 0080_factory_pause
Revises: 0079_sync_run_files_skipped
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0080_factory_pause"
down_revision: str | None = "0079_sync_run_files_skipped"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("factory_pause", "factory_stop")


def _tables(exist: bool) -> list[sa.Table]:
    """This revision's tables that exist (``exist``) or do not."""
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    return [Base.metadata.tables[t] for t in _TABLES if (t in existing) is exist]


def upgrade() -> None:
    Base.metadata.create_all(bind=op.get_bind(), tables=_tables(exist=False))


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind(), tables=_tables(exist=True))
