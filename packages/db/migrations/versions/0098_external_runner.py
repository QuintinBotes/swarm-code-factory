"""external_runner, external_run: runs an external runner executes (#208)

Adds two tables: the registered runners, and one row per run parked for one of them with
its lease. The downgrade drops both.

Idempotent like 0094: the baseline is metadata-driven, so on a fresh chain the
tables already exist and ``upgrade`` changes nothing.

Revision ID: 0098_external_runner
Revises: 0097_run_event_observer
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0098_external_runner"
down_revision: str | None = "0097_run_event_observer"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("external_runner", "external_run")


def _tables(exist: bool) -> list[sa.Table]:
    """This revision's tables that exist (``exist``) or do not."""
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    return [Base.metadata.tables[t] for t in _TABLES if (t in existing) is exist]


def upgrade() -> None:
    Base.metadata.create_all(bind=op.get_bind(), tables=_tables(exist=False))


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind(), tables=_tables(exist=True))
