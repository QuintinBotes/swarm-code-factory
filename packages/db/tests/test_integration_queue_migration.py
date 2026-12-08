"""Migration 0062: the ``integration_queue_entry`` table (#195)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent
REVISION = "0062_integration_queue"
TABLE = "integration_queue_entry"


def test_migration_0062_creates_and_drops_the_integration_queue(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    previous = ScriptDirectory.from_config(cfg).get_revision(REVISION).down_revision
    assert isinstance(previous, str)
    engine = create_engine(url)
    try:
        command.upgrade(cfg, "head")
        inspector = inspect(engine)
        columns = {c["name"] for c in inspector.get_columns(TABLE)}
        assert {"repository", "target_branch", "pr_number", "state", "commit_sha"} <= columns
        unique = [c["column_names"] for c in inspector.get_unique_constraints(TABLE)]
        assert ["workspace_id", "repository", "pr_number", "queued_head"] in unique

        command.downgrade(cfg, previous)
        assert TABLE not in inspect(engine).get_table_names()

        command.upgrade(cfg, "head")
        assert TABLE in inspect(engine).get_table_names()
    finally:
        engine.dispose()


def test_migration_0067_adds_and_drops_the_queue_column(tmp_path: Path) -> None:
    """Which queue integrates an entry: SCF's own or the host's (#259)."""
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns(TABLE)}

    try:
        command.upgrade(cfg, "0067_integration_queue_native")
        assert "queue" in columns()
        command.downgrade(cfg, "0066_dispatch_repository_routes")
        assert "queue" not in columns()
        command.upgrade(cfg, "0067_integration_queue_native")
        assert "queue" in columns()
    finally:
        engine.dispose()
