"""world_conversation and world_message: a person's saved chats (#774)

Adds the two tables. No existing row changes.

Idempotent like 0089: ``upgrade`` creates only what is missing (a fresh chain's
metadata-driven baseline already has the tables).

Revision ID: 0116_world_chat
Revises: 0110_world_opinion
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0116_world_chat"
down_revision: str | None = "0110_world_opinion"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("world_conversation", "world_message")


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
