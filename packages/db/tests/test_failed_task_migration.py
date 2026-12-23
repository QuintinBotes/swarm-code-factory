"""Migration 0114: background tasks that failed for good (#950)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import NullPool, create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent


def test_migration_0114_adds_and_drops_failed_task(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    # A kept connection would answer from the schema it saw before the migration.
    engine = create_engine(url, poolclass=NullPool)
    try:
        command.upgrade(cfg, "0114_failed_task")
        command.downgrade(cfg, "0113_past_passages")
        assert not inspect(engine).has_table("failed_task")

        command.upgrade(cfg, "0114_failed_task")
        unique = [i["name"] for i in inspect(engine).get_indexes("failed_task") if i["unique"]]
        assert unique == ["uq_failed_task_open"]
    finally:
        engine.dispose()
