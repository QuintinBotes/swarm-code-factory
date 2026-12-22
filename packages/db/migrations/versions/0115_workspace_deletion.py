"""Let a workspace be deleted while its audit record stays (#949)

The audit tables lose their foreign keys to ``workspace`` and ``app_user``, and the
triggers that keep append-only tables unchanged let a transaction delete the rows of the
one workspace it names, except the audit records.

Revision ID: 0115_workspace_deletion
Revises: 0096_repair_items
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from scf_db.base import ERASING_SQL, IMMUTABILITY_FN_SQL
from scf_db.models.world import FACT_GUARD_SQL, WORLD_GUARD_SQL

revision = "0115_workspace_deletion"
down_revision = "0096_repair_items"
branch_labels = None
depends_on = None

#: ``(table, column, table referred to, what its deletion did)``.
_KEYS = (
    ("audit_log", "workspace_id", "workspace", "CASCADE"),
    ("audit_log", "actor_id", "app_user", "SET NULL"),
    ("audit_chain_head", "workspace_id", "workspace", "CASCADE"),
    ("marketplace_audit_log", "workspace_id", "workspace", "CASCADE"),
)

_GUARDS = (IMMUTABILITY_FN_SQL, FACT_GUARD_SQL, WORLD_GUARD_SQL)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":  # SQLite, in unit tests, enforces neither
        return
    for guard in _GUARDS:
        op.execute(sa.DDL(guard))
    inspector = sa.inspect(bind)
    for table, column, _, _ in _KEYS:
        for key in inspector.get_foreign_keys(table):
            if key["constrained_columns"] == [column]:
                op.drop_constraint(str(key["name"]), table, type_="foreignkey")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for guard in _GUARDS:
        op.execute(sa.DDL(guard.replace(ERASING_SQL, "")))
    for table, column, referred, on_delete in _KEYS:
        # NOT VALID: the records of a deleted workspace stay, and no longer match.
        op.create_foreign_key(
            f"fk_{table}_{column}_{referred}",
            table,
            referred,
            [column],
            ["id"],
            ondelete=on_delete,
            postgresql_not_valid=True,
        )
