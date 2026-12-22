"""Migration 0101: external runners and the runs parked for them (#208)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent
TABLES = {"external_runner", "external_run"}


def test_migration_0101_adds_the_tables_and_its_downgrade_removes_them(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)

    command.upgrade(cfg, "0101_external_runner")
    assert set(inspect(engine).get_table_names()) >= TABLES

    command.downgrade(cfg, "0100_run_event_observer")
    assert not set(inspect(engine).get_table_names()) & TABLES

    command.upgrade(cfg, "0101_external_runner")
    assert set(inspect(engine).get_table_names()) >= TABLES
    engine.dispose()
