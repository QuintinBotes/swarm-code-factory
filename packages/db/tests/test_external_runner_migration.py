"""Migrations 0098 to 0100: external runners (#208), delivery (#261) and the opt-in (#263)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

DB_ROOT = Path(__file__).resolve().parent.parent
TABLES = {"external_runner", "external_run"}


def test_migration_0098_adds_the_tables_and_its_downgrade_removes_them(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)

    command.upgrade(cfg, "0098_external_runner")
    assert set(inspect(engine).get_table_names()) >= TABLES

    command.downgrade(cfg, "0097_run_event_observer")
    assert not set(inspect(engine).get_table_names()) & TABLES

    command.upgrade(cfg, "0098_external_runner")
    assert set(inspect(engine).get_table_names()) >= TABLES
    engine.dispose()


def test_migration_0105_adds_the_opt_in_table_and_its_downgrade_removes_it(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)

    command.upgrade(cfg, "0105_external_runner_opt_in")
    assert "external_runner_opt_in" in inspect(engine).get_table_names()
    command.downgrade(cfg, "0104_external_run_delivery")
    assert "external_runner_opt_in" not in inspect(engine).get_table_names()
    command.upgrade(cfg, "0105_external_runner_opt_in")
    assert "external_runner_opt_in" in inspect(engine).get_table_names()
    engine.dispose()


def test_migration_0099_adds_the_delivery_columns_to_a_table_that_lacks_them(
    tmp_path: Path,
) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)
    added = {"repo", "base_commit", "branch", "result", "bundle", "close_attempts"}

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("external_run")}

    command.upgrade(cfg, "0104_external_run_delivery")
    assert added <= columns()
    command.downgrade(cfg, "0098_external_runner")  # the table as 0098 made it when released
    assert not added & columns()
    with engine.begin() as conn:
        conn.execute(text("PRAGMA foreign_keys=OFF"))
        conn.execute(
            text(
                "INSERT INTO external_run (id, workspace_id, agent_run_id, started_by) "
                "VALUES ('a', 'b', 'c', 'd')"
            )
        )
    command.upgrade(cfg, "0104_external_run_delivery")
    assert added <= columns()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT close_attempts FROM external_run")).scalar() == 0
    engine.dispose()
