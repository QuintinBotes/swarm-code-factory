"""Migration 0058: the ``pm_dispatch_queue_entry`` table (#386)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent
REVISION = "0058_pm_dispatch_queue"
TABLE = "pm_dispatch_queue_entry"
COLUMNS = {
    "id",
    "workspace_id",
    "connection_id",
    "external_id",
    "priority",
    "labelled_at",
    "delivery_id",
    "payload",
    "reason",
    "dropped_at",
    "created_at",
    "updated_at",
}


def test_migration_0058_creates_and_drops_the_dispatch_queue_table(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    previous = ScriptDirectory.from_config(cfg).get_revision(REVISION).down_revision
    assert isinstance(previous, str)
    engine = create_engine(url)
    try:
        command.upgrade(cfg, previous)
        assert TABLE not in inspect(engine).get_table_names()  # this revision owns it

        command.upgrade(cfg, "head")
        inspector = inspect(engine)
        assert {c["name"] for c in inspector.get_columns(TABLE)} == COLUMNS
        fks = {fk["referred_table"] for fk in inspector.get_foreign_keys(TABLE)}
        assert {"workspace", "pm_connection"} <= fks
        unique = [c["column_names"] for c in inspector.get_unique_constraints(TABLE)]
        assert ["connection_id", "delivery_id"] in unique  # a redelivery queues nothing

        command.downgrade(cfg, previous)
        assert TABLE not in inspect(engine).get_table_names()
    finally:
        engine.dispose()
