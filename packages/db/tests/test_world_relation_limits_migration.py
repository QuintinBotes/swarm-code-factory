"""Migration 0106: a relation can be never both ways, and never to itself (#768)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

DB_ROOT = Path(__file__).resolve().parent.parent


def test_migration_0106_leaves_every_relation_as_it_was(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0106_world_relation_limits")
    command.downgrade(cfg, "0103_world_links")
    engine = create_engine(url)
    try:
        columns = {column["name"] for column in inspect(engine).get_columns("world_relation")}
        assert not {"asymmetric", "irreflexive"} & columns
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO world_relation (id, workspace_id, key, label, kind, functional, "
                    "inverse_functional, transitive, symmetric, created_at, updated_at) VALUES "
                    "(:id, :ws, 'owns', 'owns', 'state', 0, 0, 0, 0, CURRENT_TIMESTAMP, "
                    "CURRENT_TIMESTAMP)"
                ),
                {"id": "a" * 32, "ws": "b" * 32},
            )
        command.upgrade(cfg, "0106_world_relation_limits")
        with engine.connect() as conn:
            kept = conn.execute(text("SELECT key, asymmetric, irreflexive FROM world_relation"))
            assert [tuple(row) for row in kept] == [("owns", 0, 0)]
    finally:
        engine.dispose()
