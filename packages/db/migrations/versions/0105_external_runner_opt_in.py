"""external_runner_opt_in: whether a workspace allows external runners (#263)

Adds one table with one row per workspace that decided. The downgrade drops it.

Idempotent like 0101: the baseline is metadata-driven, so on a fresh chain the
table already exists and ``upgrade`` changes nothing.

Revision ID: 0105_external_runner_opt_in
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
revision: str = "0105_external_runner_opt_in"
down_revision: str | None = "0104_external_run_delivery"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("external_runner_opt_in",)


def _tables(exist: bool) -> list[sa.Table]:
    """This revision's tables that exist (``exist``) or do not."""
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    return [Base.metadata.tables[t] for t in _TABLES if (t in existing) is exist]


def upgrade() -> None:
    Base.metadata.create_all(bind=op.get_bind(), tables=_tables(exist=False))


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind(), tables=_tables(exist=True))
