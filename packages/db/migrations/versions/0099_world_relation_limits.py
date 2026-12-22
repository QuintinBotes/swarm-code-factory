"""world_relation: asymmetric and irreflexive, for more contradictions (#768)

Both default to false, which keeps today's behaviour for every relation there is.

Idempotent like 0089: ``upgrade`` adds only what is missing (a fresh chain's
metadata-driven baseline already has the columns).

Revision ID: 0099_world_relation_limits
Revises: 0098_world_links
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0099_world_relation_limits"
down_revision: str | None = "0098_world_links"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "world_relation"
_COLUMNS = ("asymmetric", "irreflexive")


def _existing() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    existing = _existing()
    for name in _COLUMNS:
        if name not in existing:
            op.add_column(
                _TABLE, sa.Column(name, sa.Boolean(), server_default=sa.false(), nullable=False)
            )


def downgrade() -> None:
    existing = _existing()
    for name in _COLUMNS:
        if name in existing:
            op.drop_column(_TABLE, name)
