"""Migration 0069: ``task.allowed_paths`` (#396)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent
REVISION = "0069_task_allowed_paths"


def _columns(engine: object) -> set[str]:
    return {c["name"] for c in inspect(engine).get_columns("task")}


def test_migration_0069_adds_and_drops_task_allowed_paths(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    previous = ScriptDirectory.from_config(cfg).get_revision(REVISION).down_revision
    assert isinstance(previous, str)
    engine = create_engine(url)
    try:
        command.upgrade(cfg, REVISION)
        assert "allowed_paths" in _columns(engine)

        command.downgrade(cfg, previous)
        assert "allowed_paths" not in _columns(engine)

        command.upgrade(cfg, REVISION)
        assert "allowed_paths" in _columns(engine)
    finally:
        engine.dispose()
