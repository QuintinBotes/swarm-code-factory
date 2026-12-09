"""Migration 0076: ``deployment.rollout`` (#226)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent


def _columns(url: str) -> set[str]:
    engine = create_engine(url)
    try:
        return {c["name"] for c in inspect(engine).get_columns("deployment")}
    finally:
        engine.dispose()


def test_migration_0076_adds_and_drops_the_rollout(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)

    command.upgrade(cfg, "0076_deployment_rollout")
    assert "rollout" in _columns(url)

    command.downgrade(cfg, "0075_chunk_is_instruction")
    assert "rollout" not in _columns(url)
    assert "state" in _columns(url)  # the table itself stays

    command.upgrade(cfg, "0076_deployment_rollout")
    assert "rollout" in _columns(url)
