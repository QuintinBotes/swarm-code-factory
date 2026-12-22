"""external_run: what a run starts from, and the bundle its runner hands in (#261)

Adds the repository target SCF resolved, the result waiting for close-out and the
size-capped git bundle, which is emptied after close-out. No existing row is rewritten.

Revision ID: 0104_external_run_delivery
Revises: 0101_external_runner
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from scf_db.base import json_type

revision = "0104_external_run_delivery"
down_revision = "0101_external_runner"
branch_labels = None
depends_on = None

_TABLE = "external_run"


def _new() -> list[sa.Column]:
    return [
        sa.Column("repo", sa.String(255), nullable=True),
        sa.Column("base_branch", sa.String(255), nullable=True),
        sa.Column("base_commit", sa.String(64), nullable=True),
        sa.Column("branch", sa.String(255), nullable=True),
        sa.Column("result", json_type(), nullable=True),
        sa.Column("bundle", sa.LargeBinary(), nullable=True),
        sa.Column("closing_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("close_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
    ]


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    # On a fresh database 0101 already created these from the metadata.
    existing = _columns()
    for column in _new():
        if column.name not in existing:
            op.add_column(_TABLE, column)


def downgrade() -> None:
    existing = _columns()
    with op.batch_alter_table(_TABLE) as batch:
        for column in reversed(_new()):
            if column.name in existing:
                batch.drop_column(column.name)
