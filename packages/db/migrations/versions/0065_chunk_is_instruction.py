"""retrieval_chunk.is_instruction: an indexed flag for repo instruction files (#524)

Context assembly found instruction files (``AGENTS.md``, ``CLAUDE.md``,
``.cursor/rules/*``) with ``path ILIKE '%AGENTS.md'``, a leading-wildcard scan
of the whole chunk table on every call. The knowledge store now sets
``is_instruction`` when it writes a chunk, and a partial index over the flagged
rows serves the lookup.

The upgrade adds the column and index when missing, then flags existing rows:
the ILIKE prefilter runs once here, and each candidate's path is checked with a
frozen copy of the store's rule (a migration never imports application code
that drifts after it ships). Idempotent like 0061; ``downgrade`` drops only
what this revision added.

Revision ID: 0065_chunk_is_instruction
Revises: 0064_repository_connection_host
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0065_chunk_is_instruction"
down_revision: str | None = "0064_repository_connection_host"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "retrieval_chunk"
_COLUMN = "is_instruction"
_INDEX = "ix_retrieval_chunk_instruction"


def _is_instruction_path(path: str | None) -> bool:
    """Frozen copy of ``scf_knowledge.text.is_instruction_path`` as of this revision."""
    if not path:
        return False
    normalised = path.replace("\\", "/")
    if normalised.rsplit("/", 1)[-1] in {"AGENTS.md", "CLAUDE.md"}:
        return True
    return "/.cursor/rules/" in f"/{normalised}"


def _columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def _indexes() -> set[str]:
    return {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(_TABLE) if i["name"]}


def upgrade() -> None:
    if _COLUMN not in _columns():
        op.add_column(
            _TABLE,
            sa.Column(_COLUMN, sa.Boolean(), server_default=sa.false(), nullable=False),
        )
    if _INDEX not in _indexes():
        op.create_index(
            _INDEX,
            _TABLE,
            ["knowledge_source_id"],
            postgresql_where=sa.text(_COLUMN),
            sqlite_where=sa.text(_COLUMN),
        )
    bind = op.get_bind()
    chunk = sa.table(_TABLE, sa.column("id"), sa.column("path"), sa.column(_COLUMN))
    path = chunk.c.path
    rows = bind.execute(
        sa.select(chunk.c.id, path).where(
            sa.or_(
                path.ilike("%AGENTS.md"),
                path.ilike("%CLAUDE.md"),
                path.ilike("%.cursor/rules/%"),
            )
        )
    ).all()
    flagged = [{"chunk_id": row.id} for row in rows if _is_instruction_path(row.path)]
    if flagged:
        bind.execute(
            sa.update(chunk)
            .where(chunk.c.id == sa.bindparam("chunk_id"))
            .values({_COLUMN: True}),
            flagged,
        )


def downgrade() -> None:
    if _INDEX in _indexes():
        op.drop_index(_INDEX, table_name=_TABLE)
    if _COLUMN in _columns():
        with op.batch_alter_table(_TABLE) as batch_op:
            batch_op.drop_column(_COLUMN)
