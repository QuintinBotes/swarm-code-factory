"""incident persistence: what the incident service kept in memory (#613)

The incident tables (timeline, alert, remediation plan, postmortem, action item) exist
since the baseline. This adds the columns the service needs to read an incident back:
``incident.repo_id``, ``incident.context``, ``incident.retry_count`` and
``remediation_plan.offending_step_ids``. An alert delivery's id becomes unique in its
workspace instead of in the whole deployment: providers number their own deliveries.

Idempotent like 0080. ``downgrade`` clears the delivery ids, which two workspaces may
share by then, so the deployment-wide index can be made again.

Revision ID: 0081_incident_persistence
Revises: 0080_source_chunk_counts
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from scf_db.base import json_type

# revision identifiers, used by Alembic.
revision: str = "0081_incident_persistence"
down_revision: str | None = "0080_source_chunk_counts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "uq_incident_alert_delivery"
_PREDICATE = sa.text("delivery_id IS NOT NULL")


def _columns() -> list[tuple[str, sa.Column]]:
    return [
        ("incident", sa.Column("repo_id", sa.Text(), nullable=True)),
        (
            "incident",
            sa.Column("context", json_type(), server_default=sa.text("'{}'"), nullable=False),
        ),
        (
            "incident",
            sa.Column("retry_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        ),
        (
            "remediation_plan",
            sa.Column(
                "offending_step_ids",
                json_type(),
                server_default=sa.text("'[]'"),
                nullable=False,
            ),
        ),
    ]


def _existing(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _unique_on(*columns: str) -> None:
    op.drop_index(_INDEX, table_name="incident_alert")
    op.create_index(
        _INDEX,
        "incident_alert",
        list(columns),
        unique=True,
        postgresql_where=_PREDICATE,
        sqlite_where=_PREDICATE,
    )


def upgrade() -> None:
    for table, column in _columns():
        if column.name not in _existing(table):
            op.add_column(table, column)
    _unique_on("workspace_id", "provider", "delivery_id")


def downgrade() -> None:
    op.execute("UPDATE incident_alert SET delivery_id = NULL")
    _unique_on("provider", "delivery_id")
    for table, column in _columns():
        if column.name in _existing(table):
            op.drop_column(table, column.name)
