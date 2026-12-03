"""line_claims: file claims and the integration slot of parallel line runs (#183)

Adds ``line_path_claim`` (the paths a line run changed on its branch, held for a
lease) and ``line_integration_slot`` (one turn per repository to bring a run
branch up to date with its base branch).

Idempotent like 0056: the baseline is metadata-driven, so on a fresh chain the
tables already exist and ``upgrade`` changes nothing.

Revision ID: 0059_line_claims
Revises: 0058_pm_provider_boards
Create Date: 2026-12-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0059_line_claims"
down_revision: str | None = "0058_pm_provider_boards"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("line_path_claim", "line_integration_slot")


def _tables(exist: bool) -> list[sa.Table]:
    """This revision's tables that exist (``exist``) or do not."""
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    return [Base.metadata.tables[t] for t in _TABLES if (t in existing) is exist]


def upgrade() -> None:
    Base.metadata.create_all(bind=op.get_bind(), tables=_tables(exist=False))


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind(), tables=_tables(exist=True))
