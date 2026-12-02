"""Migration 0060: ``change_outcome.first_commit_at`` (#227)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent


def _columns(url: str) -> set[str]:
    engine = create_engine(url)
    try:
        return {c["name"] for c in inspect(engine).get_columns("change_outcome")}
    finally:
        engine.dispose()


def test_migration_0060_adds_and_drops_the_first_commit_time(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)

    command.upgrade(cfg, "0060_change_outcome_first_commit")
    assert "first_commit_at" in _columns(url)

    command.downgrade(cfg, "0059_change_outcome_merge_commit")
    assert "first_commit_at" not in _columns(url)
    assert "merge_commit_sha" in _columns(url)

    command.upgrade(cfg, "0060_change_outcome_first_commit")
    assert "first_commit_at" in _columns(url)
