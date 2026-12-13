"""budgets per repository and change, for automatic runs, with a breach action (#626)

Widens ``budget.scope`` for ``repository`` and adds ``repository``, ``automatic_only``
and ``on_breach``. An existing budget keeps its scope, counts every run and pauses.

Idempotent like 0082. ``downgrade`` deletes the budgets only this revision can express:
kept, a cap on one repository or on automatic runs alone would become one on all spend.

Revision ID: 0087_budget_scopes
Revises: 0082_incident_persistence
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0087_budget_scopes"
down_revision: str | None = "0082_incident_persistence"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _columns() -> list[sa.Column]:
    return [
        sa.Column("repository", sa.String(512), nullable=True),
        sa.Column(
            "automatic_only", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("on_breach", sa.String(5), server_default="pause", nullable=False),
    ]


def _existing() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("budget")}


def _scope_length(length: int) -> None:
    with op.batch_alter_table("budget") as batch:
        batch.alter_column(
            "scope", existing_type=sa.String(), type_=sa.String(length), existing_nullable=False
        )


def upgrade() -> None:
    existing = _existing()
    for column in _columns():
        if column.name not in existing:
            op.add_column("budget", column)
    _scope_length(10)


def downgrade() -> None:
    op.execute(
        "DELETE FROM budget WHERE automatic_only OR scope IN ('repository', 'change')"
    )
    _scope_length(9)
    existing = _existing()
    for column in _columns():
        if column.name in existing:
            op.drop_column("budget", column.name)
