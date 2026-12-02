"""change_outcome.merge_commit_sha: the commit a landed change's merge made (#335)

Adds the nullable ``merge_commit_sha`` column and its index. A squash merge puts a
commit on the base branch whose hash is not the classified head's; a deploy names
that commit, and the deploy gate finds the change's risk class through it.

Idempotent like 0055: ``upgrade`` adds the column and index only when missing (a
fresh chain's metadata-driven 0054 already has them); ``downgrade`` drops them only
when present.

Revision ID: 0057_change_outcome_merge_commit
Revises: 0056_held_automation_action
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0057_change_outcome_merge_commit"
down_revision: str | None = "0056_held_automation_action"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "change_outcome"
_COLUMN = "merge_commit_sha"
_INDEX = "ix_change_outcome_merge_commit_sha"


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def _indexes() -> set[str]:
    return {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(_TABLE) if i["name"]}


def upgrade() -> None:
    if _COLUMN not in _columns():
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.String(64), nullable=True))
    if _INDEX not in _indexes():
        op.create_index(_INDEX, _TABLE, [_COLUMN])


def downgrade() -> None:
    if _INDEX in _indexes():
        op.drop_index(_INDEX, table_name=_TABLE)
    if _COLUMN in _columns():
        with op.batch_alter_table(_TABLE) as batch_op:
            batch_op.drop_column(_COLUMN)
