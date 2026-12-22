"""workspace_retention: how long a workspace keeps run logs and search content (#949)

Also lets the trigger of append-only tables pass a transaction that deletes the rows of
the one workspace it names, audit records excepted, as ``0115_workspace_deletion`` does.

Idempotent like 0071: on a fresh chain the baseline, made from the models, has the table.

Revision ID: 0123_workspace_retention
Revises: 0104_external_run_delivery
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import IMMUTABILITY_FN_SQL, Base

revision = "0123_workspace_retention"
down_revision = "0104_external_run_delivery"
branch_labels = None
depends_on = None

_TABLE = "workspace_retention"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(sa.DDL(IMMUTABILITY_FN_SQL))
    if not sa.inspect(bind).has_table(_TABLE):
        Base.metadata.tables[_TABLE].create(bind)


def downgrade() -> None:
    # The trigger's function stays: the workspace deletion may need it, and it refuses
    # what it refused before unless a transaction names a workspace.
    op.drop_table(_TABLE, if_exists=True)
