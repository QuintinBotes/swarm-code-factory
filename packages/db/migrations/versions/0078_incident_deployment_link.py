"""incident deployment link: foreign keys and the inferred flag (#483)

Adds ``incident.deployment_inferred`` (the link was inferred from an alert's service
and environment, not named) and, on Postgres, the foreign keys #482 left out:
``incident.deployment_id -> deployment.id`` (SET NULL) and
``change_verdict.change_outcome_id -> change_outcome.id`` (CASCADE).

The keys live only here, like ``fk_project_owner_team_id_team`` (0012). The baseline
is built from the models, so a model-level key would exist from 0001 on, and the
stepwise walk's downgrade of 0013 (``deployment``) and 0054 (``change_outcome``)
would then fail on a table another still references.

Idempotent: the column is added and each key created only when missing. A link that
names a row that no longer exists is cleared first, so the keys can be created.

Revision ID: 0078_incident_deployment_link
Revises: 0077_line_claims
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0078_incident_deployment_link"
down_revision: str | None = "0077_line_claims"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMN = "deployment_inferred"
#: (name, table, column, referred table, on delete, orphan cleanup)
_KEYS = (
    (
        "fk_incident_deployment_id_deployment",
        "incident",
        "deployment_id",
        "deployment",
        "SET NULL",
        "UPDATE incident SET deployment_id = NULL WHERE deployment_id IS NOT NULL"
        " AND deployment_id NOT IN (SELECT id FROM deployment)",
    ),
    (
        "fk_change_verdict_change_outcome_id_change_outcome",
        "change_verdict",
        "change_outcome_id",
        "change_outcome",
        "CASCADE",
        "DELETE FROM change_verdict WHERE change_outcome_id NOT IN (SELECT id FROM change_outcome)",
    ),
)


def _fk_names(table: str) -> set[str]:
    return {fk["name"] for fk in sa.inspect(op.get_bind()).get_foreign_keys(table)}


def _incident_columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("incident")}


def upgrade() -> None:
    if _COLUMN not in _incident_columns():
        op.add_column(
            "incident",
            sa.Column(_COLUMN, sa.Boolean(), server_default=sa.text("false"), nullable=False),
        )
    if op.get_bind().dialect.name != "postgresql":
        return  # SQLite cannot add a key to an existing table; the models keep plain columns
    for name, table, column, referred, ondelete, cleanup in _KEYS:
        if name not in _fk_names(table):
            op.execute(cleanup)
            op.create_foreign_key(name, table, referred, [column], ["id"], ondelete=ondelete)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        for name, table, *_ in _KEYS:
            if name in _fk_names(table):
                op.drop_constraint(name, table, type_="foreignkey")
    if _COLUMN in _incident_columns():
        with op.batch_alter_table("incident") as batch_op:
            batch_op.drop_column(_COLUMN)
