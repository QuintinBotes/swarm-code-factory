"""Migration 0071: the daily Slack digest's setting and once-a-day key (#395)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent
REVISION = "0071_slack_digest"


def test_migration_0071_creates_and_drops_the_digest_tables(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    previous = ScriptDirectory.from_config(cfg).get_revision(REVISION).down_revision
    assert isinstance(previous, str)
    engine = create_engine(url)
    try:
        command.upgrade(cfg, REVISION)
        inspector = inspect(engine)
        unique = {
            table: [c["column_names"] for c in inspector.get_unique_constraints(table)]
            for table in ("slack_digest_setting", "slack_digest_delivery")
        }
        assert ["workspace_id"] in unique["slack_digest_setting"]
        # The key that makes a digest post at most once per workspace and day.
        assert ["workspace_id", "local_date"] in unique["slack_digest_delivery"]

        command.downgrade(cfg, previous)
        tables = set(inspect(engine).get_table_names())
        assert not tables & {"slack_digest_setting", "slack_digest_delivery"}

        command.upgrade(cfg, REVISION)
        assert "slack_digest_delivery" in inspect(engine).get_table_names()
    finally:
        engine.dispose()
