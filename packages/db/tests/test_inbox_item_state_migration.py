"""Migration 0068: ``inbox_item_state`` (#389), reversible."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent


def test_migration_0068_creates_and_drops_the_inbox_item_state_table(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)
    try:
        command.upgrade(cfg, "0068_inbox_item_state")
        inspector = inspect(engine)
        assert "inbox_item_state" in inspector.get_table_names()
        # One mark per workspace, member and item.
        assert ["workspace_id", "user_id", "item_id"] in [
            i["column_names"] for i in inspector.get_indexes("inbox_item_state") if i["unique"]
        ]

        command.downgrade(cfg, "0067_integration_queue_native")
        assert "inbox_item_state" not in inspect(engine).get_table_names()

        command.upgrade(cfg, "0068_inbox_item_state")
        assert "inbox_item_state" in inspect(engine).get_table_names()
    finally:
        engine.dispose()
