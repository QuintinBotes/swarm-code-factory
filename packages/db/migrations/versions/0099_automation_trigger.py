"""automation_trigger: each automation trigger, stored with its cause (#415)

Idempotent like 0092: the baseline is metadata-driven, so on a fresh chain the table
already exists and ``upgrade`` changes nothing.

Revision ID: 0099_automation_trigger
Revises: 0098_world_document_handed
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0099_automation_trigger"
down_revision: str | None = "0098_world_document_handed"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("automation_trigger",)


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
