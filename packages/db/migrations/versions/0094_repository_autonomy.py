"""repository_autonomy: a level per repository, earned and lost (#624)

Adds ``repository_autonomy``: a repository's autonomy level, its pending promotion
proposal and the history of every change of level. The downgrade drops it.

Idempotent like 0077: the baseline is metadata-driven, so on a fresh chain the
tables already exist and ``upgrade`` changes nothing.

Revision ID: 0094_repository_autonomy
Revises: 0091_world_document_versions
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0094_repository_autonomy"
down_revision: str | None = "0091_world_document_versions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("repository_autonomy",)


def _tables(exist: bool) -> list[sa.Table]:
    """This revision's tables that exist (``exist``) or do not."""
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    return [Base.metadata.tables[t] for t in _TABLES if (t in existing) is exist]


def upgrade() -> None:
    Base.metadata.create_all(bind=op.get_bind(), tables=_tables(exist=False))


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind(), tables=_tables(exist=True))
