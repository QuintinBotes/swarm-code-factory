"""world_database: a person's own Postgres that may be asked about (#786)

Adds the table. No existing row changes.

Idempotent like 0089: ``upgrade`` creates only what is missing (a fresh chain's
metadata-driven baseline already has the table).

Revision ID: 0119_world_database
Revises: 0116_world_chat
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0119_world_database"
down_revision: str | None = "0116_world_chat"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("world_database", "world_database_question")


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    existing = _existing_tables()
    missing = [Base.metadata.tables[name] for name in _TABLES if name not in existing]
    if missing:
        Base.metadata.create_all(bind=op.get_bind(), tables=missing)


def downgrade() -> None:
    existing = _existing_tables()
    for name in reversed(_TABLES):
        if name in existing:
            op.drop_table(name)
