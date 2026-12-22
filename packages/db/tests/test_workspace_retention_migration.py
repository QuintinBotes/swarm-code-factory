"""Migration 0123: how long a workspace keeps its data (#949)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import NullPool, create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent


def test_migration_0123_adds_and_drops_workspace_retention(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    # A kept connection would answer from the schema it saw before the migration.
    engine = create_engine(url, poolclass=NullPool)
    try:
        command.upgrade(cfg, "0123_workspace_retention")
        command.downgrade(cfg, "0104_external_run_delivery")
        assert not inspect(engine).has_table("workspace_retention")

        command.upgrade(cfg, "0123_workspace_retention")
        unique = inspect(engine).get_unique_constraints("workspace_retention")
        assert [u["column_names"] for u in unique] == [["workspace_id"]]
    finally:
        engine.dispose()
