"""Migration 0098: the tables that link documents' words to the vocabulary (#762)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

DB_ROOT = Path(__file__).resolve().parent.parent
TABLES = {"world_job", "world_phrase_link", "world_fact_link", "world_check"}


def test_migration_0098_adds_the_tables_and_keeps_every_suggestion(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0098_world_links")
    command.downgrade(cfg, "0096_repair_items")

    engine = create_engine(url)
    insert = text(
        "INSERT INTO world_proposal (id, workspace_id, kind, payload, status, proposer_kind, "
        "proposer, rationale, gate, created_at, updated_at) VALUES (:id, :ws, :kind, '{}', "
        "'proposed', 'agent', 'a', '', '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
    )
    try:
        assert not TABLES & set(inspect(engine).get_table_names())
        with engine.begin() as conn:
            conn.execute(insert, {"id": uuid.uuid4().hex, "ws": "a" * 32, "kind": "fact"})
        command.upgrade(cfg, "0098_world_links")
        assert set(inspect(engine).get_table_names()) >= TABLES
        with engine.connect() as conn:
            assert conn.execute(text("SELECT kind FROM world_proposal")).scalars().all() == ["fact"]
            with pytest.raises(IntegrityError):
                conn.execute(insert, {"id": uuid.uuid4().hex, "ws": "a" * 32, "kind": "other"})
    finally:
        engine.dispose()
