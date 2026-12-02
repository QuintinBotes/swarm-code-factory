"""Migration 0057: ``change_outcome.merge_commit_sha`` (#335)."""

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


def test_migration_0057_adds_and_drops_the_merge_commit(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)

    command.upgrade(cfg, "0057_change_outcome_merge_commit")
    assert "merge_commit_sha" in _columns(url)

    command.downgrade(cfg, "0056_held_automation_action")
    assert "merge_commit_sha" not in _columns(url)
    assert "outcome" in _columns(url)  # the table itself stays

    command.upgrade(cfg, "0057_change_outcome_merge_commit")
    assert "merge_commit_sha" in _columns(url)
