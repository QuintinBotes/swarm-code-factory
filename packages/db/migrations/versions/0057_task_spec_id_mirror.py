"""task.spec_id: a plain mirror of the spec engine's spec uuid (#449)

Drops ``fk_task_spec_id_spec_document``. Specs live in the spec engine and
nothing writes ``spec_document``, so the foreign key refused every task
generated from a spec. ``epic.spec_id`` is already a plain mirror (0024).

Idempotent: the constraint is dropped only when present (SQLite does not enforce
it, so only Postgres is changed). ``downgrade`` restores it, and fails while a
task names a spec that has no ``spec_document`` row.

Revision ID: 0057_task_spec_id_mirror
Revises: 0056_held_automation_action
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0057_task_spec_id_mirror"
down_revision: str | None = "0056_held_automation_action"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "task"
_FK = "fk_task_spec_id_spec_document"


def _fk_names() -> set[str]:
    return {fk["name"] for fk in sa.inspect(op.get_bind()).get_foreign_keys(_TABLE)}


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql" and _FK in _fk_names():
        op.drop_constraint(_FK, _TABLE, type_="foreignkey")


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql" and _FK not in _fk_names():
        op.create_foreign_key(
            _FK, _TABLE, "spec_document", ["spec_id"], ["id"], ondelete="SET NULL"
        )
