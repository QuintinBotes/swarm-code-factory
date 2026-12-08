"""change_verdict and incident.deployment_id: an outcome verdict per landed change (#228)

Adds ``change_verdict`` (one row per landed change: its current verdict, when it was
decided, its evidence, and the verdicts it replaced) and the nullable
``incident.deployment_id``, the link that lets an incident fail a change's verdict.

Idempotent like 0054 and 0060: the baseline is metadata-driven, so on a fresh chain
the table and column already exist and ``upgrade`` changes nothing.

Revision ID: 0074_change_verdict
Revises: 0073_change_outcome_first_commit
Create Date: 2026-12-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0074_change_verdict"
down_revision: str | None = "0073_change_outcome_first_commit"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "change_verdict"
_COLUMN = "deployment_id"


def _inspector() -> sa.Inspector:
    return sa.inspect(op.get_bind())


def _incident_columns() -> set[str]:
    return {c["name"] for c in _inspector().get_columns("incident")}


def upgrade() -> None:
    if _TABLE not in _inspector().get_table_names():
        Base.metadata.create_all(bind=op.get_bind(), tables=[Base.metadata.tables[_TABLE]])
    if _COLUMN not in _incident_columns():
        op.add_column("incident", sa.Column(_COLUMN, sa.Uuid(as_uuid=True), nullable=True))


def downgrade() -> None:
    if _COLUMN in _incident_columns():
        with op.batch_alter_table("incident") as batch_op:
            batch_op.drop_column(_COLUMN)
    if _TABLE in _inspector().get_table_names():
        Base.metadata.drop_all(bind=op.get_bind(), tables=[Base.metadata.tables[_TABLE]])
