"""Let a workspace be deleted while its audit record stays (#949)

The audit tables lose their foreign keys to ``workspace`` and ``app_user``, and the
triggers that keep append-only tables unchanged let a transaction delete the rows of the
one workspace it names, except the audit records.

Fourteen references get an index: without it, each deleted run or task scans the whole table
that refers to it, and deleting a large workspace takes hours instead of seconds.

Revision ID: 0115_workspace_deletion
Revises: 0114_failed_task
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from scf_db.base import ERASING_SQL, IMMUTABILITY_FN_SQL
from scf_db.models.world import FACT_GUARD_SQL, WORLD_GUARD_SQL

revision = "0115_workspace_deletion"
down_revision = "0114_failed_task"
branch_labels = None
depends_on = None

#: ``(table, column, table referred to, what its deletion did)``.
_KEYS = (
    ("audit_log", "workspace_id", "workspace", "CASCADE"),
    ("audit_log", "actor_id", "app_user", "SET NULL"),
    ("audit_chain_head", "workspace_id", "workspace", "CASCADE"),
    ("marketplace_audit_log", "workspace_id", "workspace", "CASCADE"),
)

#: ``(table, column)`` of the references that get an index.
_INDEXES = (
    ("workflow_run", "task_id"),
    ("agent_run", "workflow_run_id"),
    ("agent_run", "task_id"),
    ("cost_event", "agent_run_id"),
    ("approval_request", "agent_run_id"),
    ("approval_request", "workflow_run_id"),
    ("approval_request", "task_id"),
    ("pm_task_link", "scf_task_id"),
    ("world_fact_link", "typed_fact_id"),
    ("world_derivation", "fact_id"),
    ("world_proposal", "fact_id"),
    ("world_fact", "proposal_id"),
    ("world_check", "proposal_id"),
    ("world_message", "retry_of"),
)

_GUARDS = (IMMUTABILITY_FN_SQL, FACT_GUARD_SQL, WORLD_GUARD_SQL)


def upgrade() -> None:
    # On a fresh database an earlier revision already created them from the metadata.
    for table, column in _INDEXES:
        op.create_index(f"ix_{table}_{column}", table, [column], if_not_exists=True)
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
    for table, column in _INDEXES:
        op.drop_index(f"ix_{table}_{column}", table, if_exists=True)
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
