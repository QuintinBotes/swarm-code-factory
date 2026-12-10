"""Migration 0080: ``knowledge_source``'s stored counts and their backfill (#675)."""

from __future__ import annotations

import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

DB_ROOT = Path(__file__).resolve().parent.parent
_ADDED = {"chunk_count", "embedded_chunk_count", "file_count", "newest_chunk_at"}


def test_migration_0080_counts_existing_chunks(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0080_source_chunk_counts")
    command.downgrade(cfg, "0079_sync_run_files_skipped")

    engine = create_engine(url)
    try:
        assert not _ADDED & {c["name"] for c in inspect(engine).get_columns("knowledge_source")}
        filled, empty, workspace = (uuid.uuid4().hex for _ in range(3))
        with engine.begin() as conn:
            for source in (filled, empty):
                conn.execute(
                    text(
                        "INSERT INTO knowledge_source (id, workspace_id, kind, name, uri, "
                        "sync_mode, config, created_at, updated_at) VALUES (:id, :ws, 'repo', "
                        "'n', 'u', 'full', '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    ),
                    {"id": source, "ws": workspace},
                )
            for path, n, embedding in (("a.py", 1, "[0.1]"), ("a.py", 2, None), ("b.py", 1, None)):
                conn.execute(
                    text(
                        "INSERT INTO retrieval_chunk (id, workspace_id, knowledge_source_id, "
                        "chunk_type, weight, content, path, content_hash, metadata, embedding, "
                        "token_count, is_instruction, created_at, updated_at) VALUES (:id, :ws, "
                        ":src, 'code', 1.0, 'c', :path, :hash, '{}', :embedding, 0, 0, "
                        "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    ),
                    {
                        "id": uuid.uuid4().hex,
                        "ws": workspace,
                        "src": filled,
                        "path": path,
                        "hash": f"{path}{n}",
                        "embedding": embedding,
                    },
                )

        command.upgrade(cfg, "0080_source_chunk_counts")

        with engine.connect() as conn:
            rows = {
                row.id: tuple(row)[1:]
                for row in conn.execute(
                    text(
                        "SELECT id, chunk_count, embedded_chunk_count, file_count, "
                        "newest_chunk_at IS NOT NULL FROM knowledge_source"
                    )
                )
            }
        assert rows == {filled: (3, 1, 2, 1), empty: (0, 0, 0, 0)}
    finally:
        engine.dispose()
