"""change_outcome.first_commit_at: when a landed change's first commit was authored (#227)

Adds the nullable ``first_commit_at`` column. With the landing time and the first
successful deployment to the target environment, it gives commit-to-production
lead time.

Idempotent like 0059: ``upgrade`` adds the column only when missing (a fresh
chain's metadata-driven 0054 already has it); ``downgrade`` drops it only when
present.

Revision ID: 0060_change_outcome_first_commit
Revises: 0059_change_outcome_merge_commit
Create Date: 2026-12-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0060_change_outcome_first_commit"
down_revision: str | None = "0059_change_outcome_merge_commit"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "change_outcome"
_COLUMN = "first_commit_at"


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    if _COLUMN not in _columns():
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    if _COLUMN in _columns():
        with op.batch_alter_table(_TABLE) as batch_op:
            batch_op.drop_column(_COLUMN)
