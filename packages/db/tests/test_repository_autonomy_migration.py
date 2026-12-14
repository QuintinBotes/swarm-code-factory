"""Migration 0094: a repository's autonomy level and its history (#624)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent


def test_migration_0094_adds_the_table_and_its_downgrade_removes_it(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)

    command.upgrade(cfg, "0094_repository_autonomy")
    columns = {c["name"] for c in inspect(engine).get_columns("repository_autonomy")}
    assert {"repository_connection_id", "path_area", "level", "level_since", "history"} <= columns

    command.downgrade(cfg, "0091_world_document_versions")
    assert "repository_autonomy" not in inspect(engine).get_table_names()

    command.upgrade(cfg, "0094_repository_autonomy")
    assert "repository_autonomy" in inspect(engine).get_table_names()
    engine.dispose()
