"""world_entity_past: what a thing was called, and its kind, before a person changed it (#755)

Idempotent like 0082: a fresh chain's metadata-driven baseline already has the table.

Revision ID: 0087_world_entity_past
Revises: 0082_incident_persistence
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0087_world_entity_past"
down_revision: str | None = "0082_incident_persistence"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "world_entity_past"


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        Base.metadata.tables[_TABLE].create(op.get_bind())


def downgrade() -> None:
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
