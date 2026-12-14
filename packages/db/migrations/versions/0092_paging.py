"""paging: where a workspace's pages go, and the pages it raised (#625)

Adds ``paging_setting`` and ``page``.

Idempotent like 0071: the baseline is metadata-driven, so on a fresh chain the tables
already exist and ``upgrade`` changes nothing.

Revision ID: 0092_paging
Revises: 0091_world_document_versions
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0092_paging"
down_revision: str | None = "0091_world_document_versions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("paging_setting", "page")


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    missing = [Base.metadata.tables[t] for t in _TABLES if t not in _existing_tables()]
    if missing:
        Base.metadata.create_all(bind=op.get_bind(), tables=missing)


def downgrade() -> None:
    present = [Base.metadata.tables[t] for t in _TABLES if t in _existing_tables()]
    if present:
        Base.metadata.drop_all(bind=op.get_bind(), tables=present)
