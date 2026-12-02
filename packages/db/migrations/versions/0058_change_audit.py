"""change_audit: delivered changes sampled for a person's audit (#403)

Adds ``change_audit``: one row per workflow run selected for audit when it was
marked ready for a person, with what each gate decided then and the person's
verdict once recorded. The workspace's ``audit_sample_rate`` lives in the existing
``workspace.settings`` JSON and needs no migration.

Idempotent like 0056: the baseline is metadata-driven, so on a fresh chain the
table already exists and ``upgrade`` changes nothing.

Revision ID: 0058_change_audit
Revises: 0057_task_spec_id_mirror
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0058_change_audit"
down_revision: str | None = "0057_task_spec_id_mirror"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "change_audit"


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if _TABLE not in _existing_tables():
        Base.metadata.create_all(bind=op.get_bind(), tables=[Base.metadata.tables[_TABLE]])


def downgrade() -> None:
    if _TABLE in _existing_tables():
        Base.metadata.drop_all(bind=op.get_bind(), tables=[Base.metadata.tables[_TABLE]])
