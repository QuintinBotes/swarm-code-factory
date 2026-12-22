"""world_job, world_phrase_link, world_fact_link, world_check: linking words (#762)

Adds the four tables, with the triggers that keep ``world_fact_link`` append-only, and
holds ``world_proposal.kind`` to the kinds of suggestion there are. No existing row
changes: every proposal so far is a ``fact``.

Idempotent like 0089: ``upgrade`` creates only what is missing (a fresh chain's
metadata-driven baseline already has the tables and the check).

Revision ID: 0098_world_links
Revises: 0096_repair_items
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0098_world_links"
down_revision: str | None = "0096_repair_items"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("world_job", "world_phrase_link", "world_fact_link", "world_check")
_CHECK = "ck_world_proposal_world_proposal_kind"


def _has_check() -> bool:
    checks = sa.inspect(op.get_bind()).get_check_constraints("world_proposal")
    return _CHECK in {check["name"] for check in checks}


def upgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    missing = [Base.metadata.tables[name] for name in _TABLES if name not in existing]
    if missing:
        Base.metadata.create_all(bind=bind, tables=missing)
    if not _has_check():
        with op.batch_alter_table("world_proposal") as batch_op:
            batch_op.create_check_constraint(
                op.f(_CHECK), "kind IN ('fact','link','merge','vocabulary','withdraw')"
            )


def downgrade() -> None:
    if _has_check():
        with op.batch_alter_table("world_proposal") as batch_op:
            batch_op.drop_constraint(op.f(_CHECK), type_="check")
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    for name in reversed(_TABLES):
        if name in existing:
            op.drop_table(name)
