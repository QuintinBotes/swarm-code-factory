"""slack_digest: the daily Slack digest's setting and its once-a-day key (#395)

Adds ``slack_digest_setting`` (one row per workspace: enabled, channel, local time
and time zone) and ``slack_digest_delivery`` (one row per workspace and local day,
unique on both, so a digest posts at most once a day whatever runs the beat).

Idempotent like 0056: the baseline is metadata-driven, so on a fresh chain the
tables already exist and ``upgrade`` changes nothing.

Revision ID: 0059_slack_digest
Revises: 0058_pm_provider_boards
Create Date: 2026-12-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0059_slack_digest"
down_revision: str | None = "0058_pm_provider_boards"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("slack_digest_setting", "slack_digest_delivery")


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    missing = [Base.metadata.tables[t] for t in _TABLES if t not in _existing_tables()]
    if missing:
        Base.metadata.create_all(bind=op.get_bind(), tables=missing)


def downgrade() -> None:
    present = [Base.metadata.tables[t] for t in _TABLES if t in _existing_tables()]
    if present:
        Base.metadata.drop_all(bind=op.get_bind(), tables=present)
