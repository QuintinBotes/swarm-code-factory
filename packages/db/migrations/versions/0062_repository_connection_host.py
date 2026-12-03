"""repository_connection.host and one row per repository (#372)

Adds ``host`` (``github.com`` for existing rows) so the same ``owner/name`` on
github.com, a GitHub Enterprise host and GitLab are different repositories, and
the unique key ``(workspace_id, provider, host, name)`` so a workspace registers
each repository once.

Idempotent like 0051: ``upgrade`` adds only what is missing (a fresh chain's
metadata-driven baseline already has both); ``downgrade`` drops only them.

Revision ID: 0062_repository_connection_host
Revises: 0058_pm_provider_boards
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0062_repository_connection_host"
down_revision: str | None = "0061_change_outcome_merge_commit"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "repository_connection"
_UNIQUE = "uq_repository_connection_workspace_provider_host_name"


def _shape() -> tuple[set[str], set[str | None]]:
    inspector = sa.inspect(op.get_bind())
    return (
        {c["name"] for c in inspector.get_columns(_TABLE)},
        {u["name"] for u in inspector.get_unique_constraints(_TABLE)},
    )


def upgrade() -> None:
    columns, uniques = _shape()
    # Batch mode: SQLite cannot add a constraint in place; Postgres alters directly.
    with op.batch_alter_table(_TABLE) as batch_op:
        if "host" not in columns:
            batch_op.add_column(
                sa.Column(
                    "host", sa.String(length=255), server_default="github.com", nullable=False
                )
            )
        if _UNIQUE not in uniques:
            batch_op.create_unique_constraint(
                _UNIQUE, ["workspace_id", "provider", "host", "name"]
            )


def downgrade() -> None:
    columns, uniques = _shape()
    with op.batch_alter_table(_TABLE) as batch_op:
        if _UNIQUE in uniques:
            batch_op.drop_constraint(_UNIQUE, type_="unique")
        if "host" in columns:
            batch_op.drop_column("host")
