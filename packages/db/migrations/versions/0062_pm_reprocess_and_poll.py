"""PM deliveries keep their hint and claim; connections keep poll state (#380)

Adds nullable columns and one index:

* ``pm_webhook_delivery.hint`` (the parsed, secret-free webhook hint dispatch
  needs, so a reprocessed row never depends on task arguments) and
  ``claimed_at`` (when a worker claimed the row; the new ``processing`` status
  value fits the existing ``VARCHAR`` width);
* ``pm_connection.last_polled_at``, ``poll_cursor_at``, ``poll_blocked_until``
  and ``missed_triggers`` for the periodic board poll.

Idempotent like 0055: ``upgrade`` adds a column only when it is missing (a fresh
chain's metadata-driven 0002 already has them); ``downgrade`` drops only those present.

Revision ID: 0062_pm_reprocess_and_poll
Revises: 0061_change_outcome_merge_commit
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from scf_db.base import json_type

# revision identifiers, used by Alembic.
revision: str = "0062_pm_reprocess_and_poll"
down_revision: str | None = "0061_change_outcome_merge_commit"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _columns() -> dict[str, list[sa.Column]]:
    return {
        "pm_webhook_delivery": [
            sa.Column("hint", json_type(), nullable=True),
            sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        ],
        "pm_connection": [
            sa.Column("last_polled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("poll_cursor_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("poll_blocked_until", sa.DateTime(timezone=True), nullable=True),
            sa.Column("missed_triggers", json_type(), nullable=True),
        ],
    }


def _present(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


_INDEX = "ix_pm_webhook_delivery_status_received"


def _indexes() -> set[str]:
    return {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("pm_webhook_delivery")}


def upgrade() -> None:
    for table, columns in _columns().items():
        present = _present(table)
        for column in columns:
            if column.name not in present:
                op.add_column(table, column)
    if _INDEX not in _indexes():
        op.create_index(_INDEX, "pm_webhook_delivery", ["status", "received_at"])


def downgrade() -> None:
    if _INDEX in _indexes():
        op.drop_index(_INDEX, table_name="pm_webhook_delivery")
    for table, columns in _columns().items():
        present = _present(table)
        with op.batch_alter_table(table) as batch_op:
            for column in columns:
                if column.name in present:
                    batch_op.drop_column(column.name)
