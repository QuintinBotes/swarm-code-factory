"""knowledge_source: when a source is read again (#778)

Adds ``refresh_minutes``, ``next_refresh_at`` and ``failures``. An MCP source that syncs
today keeps being read as often as it is now; every other source starts as by hand.
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0112_source_refresh"
down_revision = "0104_external_run_delivery"
branch_labels = None
depends_on = None

_TABLE = "knowledge_source"
#: ``DEFAULT_MCP_FRESHNESS_SLA_MINUTES`` as it was when this was written.
_MCP_MINUTES = 30


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    # On a fresh database an earlier revision already created these from the metadata.
    present = _columns()
    for column in (
        sa.Column("refresh_minutes", sa.Integer(), nullable=True),
        sa.Column("next_refresh_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failures", sa.Integer(), server_default=sa.text("0"), nullable=False),
    ):
        if column.name not in present:
            op.add_column(_TABLE, column)

    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT id, config, freshness_sla_minutes FROM knowledge_source "
            "WHERE kind = 'mcp' AND sync_mode = 'sync_and_index'"
        )
    ).all()
    for source_id, config, minutes in rows:
        found = json.loads(config) if isinstance(config, str) else config
        if (found or {}).get("index_status") not in ("ready", "error"):
            continue  # what the MCP sweep skipped until now
        bind.execute(
            sa.text(
                "UPDATE knowledge_source SET refresh_minutes = :minutes, "
                "next_refresh_at = CURRENT_TIMESTAMP WHERE id = :id"
            ),
            {"minutes": minutes or _MCP_MINUTES, "id": source_id},
        )


def downgrade() -> None:
    present = _columns()
    with op.batch_alter_table(_TABLE) as batch:
        for name in ("refresh_minutes", "next_refresh_at", "failures"):
            if name in present:
                batch.drop_column(name)
