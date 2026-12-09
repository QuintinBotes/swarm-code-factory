"""Migration 0080: three columns get their scf_* names (#595)."""

from __future__ import annotations

import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

DB_ROOT = Path(__file__).resolve().parent.parent
PREVIOUS = "0079_sync_run_files_skipped"
RENAMED = {
    "pm_task_link": {
        "forge_task_id": "scf_task_id",
        "forge_version_at_sync": "scf_version_at_sync",
    },
    "benchmark_submission": {"forge_version": "scf_version"},
}


def _columns(url: str, table: str) -> set[str]:
    engine = create_engine(url)
    try:
        return {c["name"] for c in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def _config(tmp_path: Path) -> tuple[Config, str]:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg, url


def test_a_database_from_before_the_rename_gets_the_new_names_and_keeps_its_values(
    tmp_path: Path,
) -> None:
    cfg, url = _config(tmp_path)
    command.upgrade(cfg, PREVIOUS)
    # The baseline builds tables from today's models: give them the names an install
    # from before the rename has, and a value to carry over.
    engine = create_engine(url)
    task_id = uuid.uuid4().hex
    try:
        with engine.begin() as conn:
            for table, names in RENAMED.items():
                for old, new in names.items():
                    conn.execute(text(f"ALTER TABLE {table} RENAME COLUMN {new} TO {old}"))
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            conn.execute(
                text(
                    "INSERT INTO pm_task_link (id, workspace_id, connection_id, forge_task_id,"
                    " provider, external_id, external_key, external_url, sync_state,"
                    " created_at, updated_at) VALUES (:id, :ws, :conn, :task, 'jira', 'X-1',"
                    " 'X-1', 'https://x', 'synced', '2026-01-01', '2026-01-01')"
                ),
                {
                    "id": uuid.uuid4().hex,
                    "ws": uuid.uuid4().hex,
                    "conn": uuid.uuid4().hex,
                    "task": task_id,
                },
            )
    finally:
        engine.dispose()

    command.upgrade(cfg, "head")
    for table, names in RENAMED.items():
        columns = _columns(url, table)
        assert set(names.values()) <= columns
        assert not set(names) & columns
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            assert conn.execute(text("SELECT scf_task_id FROM pm_task_link")).scalar() == task_id
            unique = [
                c["column_names"] for c in inspect(engine).get_unique_constraints("pm_task_link")
            ]
            assert ["connection_id", "scf_task_id"] in unique
    finally:
        engine.dispose()

    command.downgrade(cfg, PREVIOUS)
    for table, names in RENAMED.items():
        assert set(names) <= _columns(url, table)


def test_a_new_database_already_has_the_new_names(tmp_path: Path) -> None:
    cfg, url = _config(tmp_path)
    command.upgrade(cfg, "head")
    for table, names in RENAMED.items():
        assert set(names.values()) <= _columns(url, table)
