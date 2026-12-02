"""task.allowed_paths: the paths a task's change may touch (#396)

Adds ``task.allowed_paths``, a JSON list of globs. The diff's ``scope`` gate pauses
a run whose change touches a path outside them; empty (every existing task) means
undeclared, and only the default branch's ``write_rules`` apply.

Idempotent like 0044: ``upgrade`` adds the column only when missing;
``downgrade`` drops only what this revision introduced.

Revision ID: 0057_task_allowed_paths
Revises: 0056_held_automation_action
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from scf_db.base import json_type

# revision identifiers, used by Alembic.
revision: str = "0057_task_allowed_paths"
down_revision: str | None = "0056_held_automation_action"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "task"
_COLUMN = "allowed_paths"


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    if _COLUMN not in _columns():
        op.add_column(
            _TABLE,
            sa.Column(_COLUMN, json_type(), server_default=sa.text("'[]'"), nullable=False),
        )


def downgrade() -> None:
    if _COLUMN in _columns():
        op.drop_column(_TABLE, _COLUMN)
