"""Migration 0065: ``retrieval_chunk.is_instruction`` and its backfill (#524)."""

from __future__ import annotations

import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

DB_ROOT = Path(__file__).resolve().parent.parent


def test_migration_0065_flags_existing_instruction_files(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0065_chunk_is_instruction")
    command.downgrade(cfg, "0064_repository_connection_host")

    engine = create_engine(url)
    try:
        assert "is_instruction" not in {
            c["name"] for c in inspect(engine).get_columns("retrieval_chunk")
        }
        paths = ["AGENTS.md", "sub/CLAUDE.md", ".cursor/rules/a.mdc", "NOT_AGENTS.md", "x.py"]
        with engine.begin() as conn:
            for path in paths:
                conn.execute(
                    text(
                        "INSERT INTO retrieval_chunk (id, workspace_id, knowledge_source_id, "
                        "chunk_type, weight, content, path, content_hash, metadata, "
                        "token_count, created_at, updated_at) VALUES (:id, :ws, :src, 'doc', "
                        "1.0, 'c', :path, :path, '{}', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    ),
                    {
                        "id": uuid.uuid4().hex,
                        "ws": uuid.uuid4().hex,
                        "src": uuid.uuid4().hex,
                        "path": path,
                    },
                )

        command.upgrade(cfg, "0065_chunk_is_instruction")

        with engine.connect() as conn:
            flagged = dict(
                conn.execute(text("SELECT path, is_instruction FROM retrieval_chunk")).all()
            )
        assert {path: bool(value) for path, value in flagged.items()} == {
            "AGENTS.md": True,
            "sub/CLAUDE.md": True,
            ".cursor/rules/a.mdc": True,
            "NOT_AGENTS.md": False,
            "x.py": False,
        }
        assert "ix_retrieval_chunk_instruction" in {
            i["name"] for i in inspect(engine).get_indexes("retrieval_chunk")
        }
    finally:
        engine.dispose()
