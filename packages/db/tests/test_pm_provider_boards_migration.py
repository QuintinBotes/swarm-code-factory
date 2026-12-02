"""Migration 0057 and the stored PM provider vocabulary (#371)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from scf_contracts.pm import PMProvider as ContractsPMProvider
from scf_db.models.enums import PMProvider

DB_ROOT = Path(__file__).resolve().parent.parent
UNIQUE = "uq_pm_connection_project_provider"


def test_stored_providers_match_the_contracts() -> None:
    assert {p.value for p in PMProvider} == {p.value for p in ContractsPMProvider}


def _uniques(url: str) -> set[str | None]:
    engine = create_engine(url)
    try:
        return {u["name"] for u in inspect(engine).get_unique_constraints("pm_connection")}
    finally:
        engine.dispose()


def test_migration_0057_drops_and_restores_the_project_provider_key(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)

    command.upgrade(cfg, "0057_pm_provider_boards")
    assert UNIQUE not in _uniques(url)
    assert "uq_pm_connection_workspace_provider_extkey" in _uniques(url)

    command.downgrade(cfg, "0056_held_automation_action")
    assert UNIQUE in _uniques(url)

    command.upgrade(cfg, "0057_pm_provider_boards")
    assert UNIQUE not in _uniques(url)
