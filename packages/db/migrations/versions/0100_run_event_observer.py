"""Who observed a run event: SCF, or an external runner (#204, ADR-0022)."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0100_run_event_observer"
down_revision = "0099_automation_trigger"
branch_labels = None
depends_on = None

_TABLE = "agent_run_event"


def _has_column() -> bool:
    return "observed_by" in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    if not _has_column():  # a fresh database: 0043 created it from the metadata
        op.add_column(
            _TABLE, sa.Column("observed_by", sa.String(64), nullable=False, server_default="forge")
        )


def downgrade() -> None:
    if _has_column():
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column("observed_by")
