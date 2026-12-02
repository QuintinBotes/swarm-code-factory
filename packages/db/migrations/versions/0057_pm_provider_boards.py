"""pm providers: every shipped tracker, several boards per project (#371)

The stored ``PMProvider`` now holds every value of the contracts enum. Its
columns are VARCHARs sized to the longest value (``github_projects``, 15), so
this revision widens them on Postgres where an older chain left them narrower,
and drops ``uq_pm_connection_project_provider`` so one project can hold several
boards of one provider. ``uq_pm_connection_workspace_provider_extkey`` still
stops the same board being connected twice.

Idempotent like 0033 and 0051: a fresh chain's metadata-driven 0002 already has
the new shape, so ``upgrade`` changes only what differs. ``downgrade`` restores
the unique key (it fails if a project already holds two boards of one
provider, which the old schema cannot represent) and keeps the wider columns.

Revision ID: 0057_pm_provider_boards
Revises: 0056_held_automation_action
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0057_pm_provider_boards"
down_revision: str | None = "0056_held_automation_action"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TARGET_LEN = len("github_projects")
_PROVIDER_TABLES = ("pm_connection", "pm_task_link", "pm_webhook_delivery")
_UNIQUE = "uq_pm_connection_project_provider"


def _unique_names() -> set[str | None]:
    return {u["name"] for u in sa.inspect(op.get_bind()).get_unique_constraints("pm_connection")}


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        inspector = sa.inspect(bind)
        for table in _PROVIDER_TABLES:
            column = next(c for c in inspector.get_columns(table) if c["name"] == "provider")
            if (getattr(column["type"], "length", None) or 0) < _TARGET_LEN:
                op.alter_column(
                    table,
                    "provider",
                    type_=sa.String(length=_TARGET_LEN),
                    existing_nullable=False,
                )
    if _UNIQUE in _unique_names():
        # Batch mode: SQLite cannot drop a constraint in place; Postgres alters directly.
        with op.batch_alter_table("pm_connection") as batch_op:
            batch_op.drop_constraint(_UNIQUE, type_="unique")


def downgrade() -> None:
    if _UNIQUE not in _unique_names():
        with op.batch_alter_table("pm_connection") as batch_op:
            batch_op.create_unique_constraint(_UNIQUE, ["project_id", "provider"])
