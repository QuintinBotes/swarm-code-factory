"""Migration 0059: ``repository_connection.host`` and its unique key (#372), reversible."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent
UNIQUE = "uq_repository_connection_workspace_provider_host_name"


def _shape(url: str) -> tuple[set[str], set[str | None]]:
    engine = create_engine(url)
    try:
        inspector = inspect(engine)
        return (
            {c["name"] for c in inspector.get_columns("repository_connection")},
            {u["name"] for u in inspector.get_unique_constraints("repository_connection")},
        )
    finally:
        engine.dispose()


def test_migration_0059_adds_and_drops_the_host_and_its_key(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)

    command.upgrade(cfg, "0062_repository_connection_host")
    columns, uniques = _shape(url)
    assert "host" in columns and UNIQUE in uniques

    command.downgrade(cfg, "0061_change_outcome_merge_commit")
    columns, uniques = _shape(url)
    assert "host" not in columns and "name" in columns
    assert UNIQUE not in uniques

    command.upgrade(cfg, "0062_repository_connection_host")
    assert "host" in _shape(url)[0]
