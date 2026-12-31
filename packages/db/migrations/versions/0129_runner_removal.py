"""external_runner.removed_at, external_run.result_sha256: remove a runner, repeat a result.

A removed runner keeps its row: its runs name it, and deleting it would delete their leases.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0129_runner_removal"
down_revision = "0128_world_fact_reasons"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "external_runner", sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("external_run", sa.Column("result_sha256", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("external_run", "result_sha256")
    op.drop_column("external_runner", "removed_at")
