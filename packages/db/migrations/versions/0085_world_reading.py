"""world_document and world_allowance: reading synced documents for facts (#760)

Adds the two tables, ``world_evidence.document_id`` with the index that keeps one
reading from quoting a place twice, the triggers that refuse a TRUNCATE of the world
tables that are only ever added to, and price rows for the default cheap models, so
that what a reading costs is counted. No existing fact or quote is rewritten.

Idempotent like 0081: ``upgrade`` creates only what is missing (a fresh chain's
metadata-driven baseline already has the tables, the column and the triggers).

Revision ID: 0085_world_reading
Revises: 0082_incident_persistence
Create Date: 2026-12-10
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base, truncate_trigger_sql

# revision identifiers, used by Alembic.
revision: str = "0085_world_reading"
down_revision: str | None = "0082_incident_persistence"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("world_document", "world_allowance")
_INDEX = "uq_world_evidence_place"
_FK = "fk_world_evidence_document_id_world_document"
_APPEND_ONLY = (
    "world_fact",
    "world_evidence",
    "world_extraction_drop",
    "world_derivation",
    "world_decision",
    "world_fact_feedback",
)
#: The junior tier of each provider: (provider, model, prompt, completion) in USD per 1k tokens.
_PRICES = (
    ("anthropic", "claude-haiku-5-5", "0.0001", "0.0005"),
    ("openai", "gpt-6-luna", "0.0001", "0.0005"),
)


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("world_evidence")
    return "document_id" in {c["name"] for c in columns}


def _has_index() -> bool:
    indexes = sa.inspect(op.get_bind()).get_indexes("world_evidence")
    return _INDEX in {i["name"] for i in indexes}


def upgrade() -> None:
    bind = op.get_bind()
    postgres = bind.dialect.name == "postgresql"
    existing = _existing_tables()
    missing = [Base.metadata.tables[name] for name in _TABLES if name not in existing]
    if missing:
        Base.metadata.create_all(bind=bind, tables=missing)
    if not _has_column():
        op.add_column("world_evidence", sa.Column("document_id", sa.Uuid(), nullable=True))
    if not _has_index():
        op.create_index(
            _INDEX,
            "world_evidence",
            ["fact_id", "document_id", "chunk_index", "start_offset"],
            unique=True,
        )
    if postgres:
        # The key lives only here, like those of 0078: SQLite cannot add one to a table.
        keys = sa.inspect(bind).get_foreign_keys("world_evidence")
        if _FK not in {key["name"] for key in keys}:
            op.create_foreign_key(
                _FK, "world_evidence", "world_document", ["document_id"], ["id"], ondelete="CASCADE"
            )
        for table in _APPEND_ONLY:
            op.execute(f"DROP TRIGGER IF EXISTS {table}_no_truncate ON {table}")
            op.execute(truncate_trigger_sql(table))

    prices = Base.metadata.tables["model_price"]
    now = datetime.now(UTC)
    for provider, model, prompt, completion in _PRICES:
        priced = bind.execute(
            sa.select(prices.c.id).where(
                prices.c.workspace_id.is_(None),
                prices.c.provider == provider,
                prices.c.model == model,
            )
        ).first()
        if priced is None:
            bind.execute(
                prices.insert().values(
                    id=uuid.uuid4(),
                    workspace_id=None,
                    provider=provider,
                    model=model,
                    kind="completion",
                    prompt_usd_per_1k=Decimal(prompt),
                    completion_usd_per_1k=Decimal(completion),
                    currency="USD",
                    effective_from=now,
                    created_at=now,
                    updated_at=now,
                )
            )


def downgrade() -> None:
    # The price rows stay: cost events may name them.
    if op.get_bind().dialect.name == "postgresql":
        for table in _APPEND_ONLY:
            op.execute(f"DROP TRIGGER IF EXISTS {table}_no_truncate ON {table}")
    if _has_index():
        op.drop_index(_INDEX, "world_evidence")
    if _has_column():
        with op.batch_alter_table("world_evidence") as batch_op:
            batch_op.drop_column("document_id")
    existing = _existing_tables()
    for name in _TABLES:
        if name in existing:
            op.drop_table(name)
