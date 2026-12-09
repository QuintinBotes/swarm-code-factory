"""Migration 0074: ``change_verdict`` and ``incident.deployment_id`` (#228)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent


def _shape(url: str) -> tuple[bool, bool]:
    engine = create_engine(url)
    try:
        found = inspect(engine)
        incident = {c["name"] for c in found.get_columns("incident")}
        return "change_verdict" in found.get_table_names(), "deployment_id" in incident
    finally:
        engine.dispose()


def test_migration_0074_adds_and_drops_the_verdict_table_and_incident_link(
    tmp_path: Path,
) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)

    command.upgrade(cfg, "0074_change_verdict")
    assert _shape(url) == (True, True)

    command.downgrade(cfg, "0073_change_outcome_first_commit")
    assert _shape(url) == (False, False)

    command.upgrade(cfg, "0074_change_verdict")
    assert _shape(url) == (True, True)
