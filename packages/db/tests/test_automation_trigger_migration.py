"""Migration 0097: each automation trigger, stored with its cause (#415)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent
REVISION = "0097_automation_trigger"
TABLES = {"automation_trigger"}


def test_migration_0097_creates_and_drops_the_trigger_table(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    previous = ScriptDirectory.from_config(cfg).get_revision(REVISION).down_revision
    assert isinstance(previous, str)
    engine = create_engine(url)
    try:
        command.upgrade(cfg, REVISION)
        # The key that stores one event once.
        unique = inspect(engine).get_unique_constraints("automation_trigger")
        assert ["trigger_event_id"] in [c["column_names"] for c in unique]

        command.downgrade(cfg, previous)
        assert not set(inspect(engine).get_table_names()) & TABLES

        command.upgrade(cfg, REVISION)
        assert set(inspect(engine).get_table_names()) >= TABLES
    finally:
        engine.dispose()
