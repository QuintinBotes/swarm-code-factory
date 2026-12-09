"""Migration 0079: ``knowledge_sync_run.files_skipped`` and its sample (#588)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent
_ADDED = {"files_skipped", "files_skipped_sample"}


def _columns(url: str) -> set[str]:
    engine = create_engine(url)
    try:
        return {c["name"] for c in inspect(engine).get_columns("knowledge_sync_run")}
    finally:
        engine.dispose()


def test_migration_0079_adds_and_drops_the_skip_reasons(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)

    command.upgrade(cfg, "0079_sync_run_files_skipped")
    assert _columns(url) >= _ADDED

    command.downgrade(cfg, "0078_incident_deployment_link")
    assert not _ADDED & _columns(url)
    assert "resources_skipped" in _columns(url)  # the table itself stays

    command.upgrade(cfg, "0079_sync_run_files_skipped")
    assert _columns(url) >= _ADDED
