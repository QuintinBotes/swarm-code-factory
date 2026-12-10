"""Migration 0081: a kind's one parent becomes a list, and back (#754)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

DB_ROOT = Path(__file__).resolve().parent.parent


def test_migration_0081_carries_parents_over_and_back(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0081_world_class_parents")
    command.downgrade(cfg, "0080_source_chunk_counts")

    def stored(column: str) -> dict[str, str | None]:
        with engine.connect() as conn:
            rows = conn.execute(text(f"SELECT key, {column} FROM world_class"))
            return {row[0]: row[1] for row in rows}

    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            for key, parent in (("thing", None), ("company", "thing")):
                conn.execute(
                    text(
                        "INSERT INTO world_class (id, workspace_id, key, label, parent_key, "
                        "disjoint_with, created_at, updated_at) VALUES (:id, :ws, :key, :key, "
                        ":parent, '[]', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    ),
                    {"id": uuid.uuid4().hex, "ws": "a" * 32, "key": key, "parent": parent},
                )

        command.upgrade(cfg, "0081_world_class_parents")
        parents = {key: json.loads(value or "") for key, value in stored("parent_keys").items()}
        assert parents == {"thing": [], "company": ["thing"]}

        with engine.begin() as conn:
            conn.execute(
                text("UPDATE world_class SET parent_keys = :keys WHERE key = 'company'"),
                {"keys": json.dumps(["thing", "other"])},
            )
        command.downgrade(cfg, "0080_source_chunk_counts")
        assert stored("parent_key") == {"thing": None, "company": "thing"}
    finally:
        engine.dispose()
