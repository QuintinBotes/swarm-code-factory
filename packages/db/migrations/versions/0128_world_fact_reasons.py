"""world_fact: allow the reason ``unstated`` in every upgraded database (#744).

On a database from before 0089, that revision makes ``world_document`` from today's models,
so 0091 finds its columns there and skips the reason it adds beside them. Such a database
refuses to withdraw a fact that its document no longer states.
"""

from __future__ import annotations

from alembic import op

revision = "0128_world_fact_reasons"
down_revision = "0127_world_auto_accept"
branch_labels = None
depends_on = None

_CHECK = "ck_world_fact_world_fact_tombstone_pair"


def upgrade() -> None:
    with op.batch_alter_table("world_fact") as batch_op:
        batch_op.drop_constraint(op.f(_CHECK), type_="check")
        batch_op.create_check_constraint(
            op.f(_CHECK),
            "(invalidated_at IS NULL AND invalidated_reason IS NULL) "
            "OR (invalidated_at IS NOT NULL AND invalidated_reason IS NOT NULL "
            "AND invalidated_reason IN ('superseded','retracted','underived',"
            "'source_deleted','merged_away','removed','unstated'))",
        )


def downgrade() -> None:
    """Nothing: 0127 expects the same reasons, and 0091 takes ``unstated`` away."""
