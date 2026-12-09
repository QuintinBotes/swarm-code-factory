"""deployment.rollout: a gated rollout's live state (#226)

Adds the nullable JSON ``rollout`` column: a canary's strategy, its health
evaluations so far and its decision. A direct promotion leaves it ``NULL``. The new
``canary`` state needs no change: ``deployment.state`` is a string column without a
CHECK constraint.

Idempotent like 0061: ``upgrade`` adds the column only when missing (a fresh chain's
metadata-driven baseline already has it); ``downgrade`` drops it only when present.

Revision ID: 0076_deployment_rollout
Revises: 0075_chunk_is_instruction
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from scf_db.base import json_type

# revision identifiers, used by Alembic.
revision: str = "0076_deployment_rollout"
down_revision: str | None = "0075_chunk_is_instruction"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "deployment"
_COLUMN = "rollout"


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    if _COLUMN not in _columns():
        op.add_column(_TABLE, sa.Column(_COLUMN, json_type(), nullable=True))


def downgrade() -> None:
    if _COLUMN in _columns():
        with op.batch_alter_table(_TABLE) as batch_op:
            batch_op.drop_column(_COLUMN)
