"""board_route and board_route_target: the repositories each board may change (#373)

Adds ``board_route`` (one rule of a tracker connection or a native project: a
priority, a match and, through ``board_route_target``, one or more repository
connections with a role and an optional base branch). Workspace-scoped through the
route.

Idempotent like 0054: the baseline is metadata-driven, so on a fresh chain the
tables already exist and ``upgrade`` changes nothing.

Revision ID: 0061_board_routes
Revises: 0058_repository_connection_host
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0061_board_routes"
down_revision: str | None = "0058_repository_connection_host"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES: tuple[str, ...] = ("board_route", "board_route_target")


def _owned_tables() -> list[sa.Table]:
    by_name = {t.name: t for t in Base.metadata.sorted_tables}
    return [by_name[name] for name in _TABLES if name in by_name]


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    existing = _existing_tables()
    to_create = [t for t in _owned_tables() if t.name not in existing]
    if to_create:
        Base.metadata.create_all(bind=op.get_bind(), tables=to_create)


def downgrade() -> None:
    existing = _existing_tables()
    to_drop = [t for t in reversed(_owned_tables()) if t.name in existing]
    if to_drop:
        Base.metadata.drop_all(bind=op.get_bind(), tables=to_drop)
