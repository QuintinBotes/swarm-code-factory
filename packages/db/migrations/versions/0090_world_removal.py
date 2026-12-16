"""world_removal: removing a fact's content for good (#759)

Adds the record of what was removed, ``world_fact.removed_at`` with the reason
``removed``, and the guards that let the database blank a world row once, when such a
record names it. No existing fact is rewritten.

Idempotent like 0089: a fresh chain's metadata-driven baseline already has the column,
the reason and the guards.

Revision ID: 0090_world_removal
Revises: 0089_world_reading
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base
from scf_db.models.world import (
    FACT_GUARD_SQL,
    WORLD_GUARD_SQL,
    world_guard_trigger_sql,
)

# revision identifiers, used by Alembic.
revision: str = "0090_world_removal"
down_revision: str | None = "0089_world_reading"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "world_removal"
_CHECK = "ck_world_fact_world_fact_tombstone_pair"
_REASONS = "'superseded','retracted','underived','source_deleted','merged_away'"

#: ``world_fact``'s guard as it was before this revision.
_OLD_FACT_GUARD = """
    CREATE OR REPLACE FUNCTION forge_world_fact_guard() RETURNS trigger AS $$
    BEGIN
        IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'world_fact is append-only';
        END IF;
        IF OLD.invalidated_at IS NOT NULL THEN
            RAISE EXCEPTION 'world_fact %% is already invalidated', OLD.id;
        END IF;
        IF (to_jsonb(NEW) - 'invalidated_at' - 'invalidated_reason' - 'updated_at')
           IS DISTINCT FROM
           (to_jsonb(OLD) - 'invalidated_at' - 'invalidated_reason' - 'updated_at')
        THEN
            RAISE EXCEPTION 'world_fact %% may only be invalidated', OLD.id;
        END IF;
        IF NEW.invalidated_at IS NULL THEN
            RAISE EXCEPTION 'world_fact %% may only be invalidated', OLD.id;
        END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql;
"""


#: The tables this revision guards; a later one guards the tables it adds.
_GUARDED = ("world_fact", "world_evidence", "world_extraction_drop", "world_decision")


def _trigger(table: str) -> str:
    return f"{table}_{'tombstone' if table == 'world_fact' else 'immutable'}"


def _drop_guards() -> None:
    for table in _GUARDED:
        op.execute(f"DROP TRIGGER IF EXISTS {_trigger(table)} ON {table}")


def _has_table() -> bool:
    return sa.inspect(op.get_bind()).has_table(_TABLE)


def _has_column() -> bool:
    columns = sa.inspect(op.get_bind()).get_columns("world_fact")
    return "removed_at" in {c["name"] for c in columns}


def _set_reasons(reasons: str) -> None:
    with op.batch_alter_table("world_fact") as batch_op:
        batch_op.drop_constraint(op.f(_CHECK), type_="check")
        batch_op.create_check_constraint(
            op.f(_CHECK),
            "(invalidated_at IS NULL AND invalidated_reason IS NULL) "
            "OR (invalidated_at IS NOT NULL AND invalidated_reason IS NOT NULL "
            f"AND invalidated_reason IN ({reasons}))",
        )


def upgrade() -> None:
    bind = op.get_bind()
    if not _has_table():
        Base.metadata.create_all(bind=bind, tables=[Base.metadata.tables[_TABLE]])
    if not _has_column():
        op.add_column(
            "world_fact", sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True)
        )
        _set_reasons(f"{_REASONS},'removed'")
    if bind.dialect.name == "postgresql":
        op.execute(sa.DDL(FACT_GUARD_SQL))
        op.execute(sa.DDL(WORLD_GUARD_SQL))
        _drop_guards()
        for table in _GUARDED:
            op.execute(sa.DDL(world_guard_trigger_sql(table)))


def downgrade() -> None:
    # What was removed stays removed: only the record of it goes.
    postgres = op.get_bind().dialect.name == "postgresql"
    if postgres:
        _drop_guards()
    op.execute(
        "UPDATE world_fact SET invalidated_reason = 'retracted' "
        "WHERE invalidated_reason = 'removed'"
    )
    _set_reasons(_REASONS)
    with op.batch_alter_table("world_fact") as batch_op:
        batch_op.drop_column("removed_at")
    if postgres:
        op.execute(sa.DDL(_OLD_FACT_GUARD))
        op.execute(
            "CREATE TRIGGER world_fact_tombstone BEFORE UPDATE OR DELETE ON world_fact "
            "FOR EACH ROW EXECUTE FUNCTION forge_world_fact_guard()"
        )
        for table in _GUARDED:
            if table != "world_fact":
                op.execute(
                    f"CREATE TRIGGER {_trigger(table)} BEFORE UPDATE OR DELETE ON {table} "
                    "FOR EACH ROW EXECUTE FUNCTION forge_block_mutation()"
                )
        op.execute("DROP FUNCTION IF EXISTS scf_world_guard()")
    op.drop_table(_TABLE)
