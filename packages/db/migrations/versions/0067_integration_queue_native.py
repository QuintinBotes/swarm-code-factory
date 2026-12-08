"""integration_queue_entry.queue: which queue integrates the entry (#259)

Adds the ``queue`` column: ``scf`` for SCF's own queue (every row before it) or
``native`` for the repository host's merge queue.

Idempotent like 0055: ``upgrade`` adds the column only when it is missing (a fresh
chain's metadata-driven baseline and 0062 already have it); ``downgrade`` drops it
only when present.

Revision ID: 0067_integration_queue_native
Revises: 0066_dispatch_repository_routes
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0067_integration_queue_native"
down_revision: str | None = "0066_dispatch_repository_routes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "integration_queue_entry"
_COLUMN = "queue"


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    if _COLUMN not in _columns():
        op.add_column(
            _TABLE, sa.Column(_COLUMN, sa.String(16), nullable=False, server_default="scf")
        )


def downgrade() -> None:
    if _COLUMN in _columns():
        with op.batch_alter_table(_TABLE) as batch_op:
            batch_op.drop_column(_COLUMN)
