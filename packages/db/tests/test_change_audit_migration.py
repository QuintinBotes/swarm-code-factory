"""Migration 0070: the ``change_audit`` table (#403 criterion 6)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent
REVISION = "0070_change_audit"
TABLE = "change_audit"
COLUMNS = {
    "id",
    "workspace_id",
    "workflow_run_id",
    "reason",
    "criteria",
    "gates",
    "verdicts",
    "would_accept",
    "note",
    "audited_by",
    "audited_at",
    "created_at",
    "updated_at",
}


def test_migration_0070_creates_and_drops_the_change_audit_table(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    previous = ScriptDirectory.from_config(cfg).get_revision(REVISION).down_revision
    assert isinstance(previous, str)
    engine = create_engine(url)
    try:
        command.upgrade(cfg, REVISION)
        inspector = inspect(engine)
        assert {c["name"] for c in inspector.get_columns(TABLE)} == COLUMNS
        fks = {fk["referred_table"] for fk in inspector.get_foreign_keys(TABLE)}
        assert {"workspace", "workflow_run"} <= fks
        unique = [c["column_names"] for c in inspector.get_unique_constraints(TABLE)]
        assert ["workflow_run_id"] in unique  # one audit per delivered change

        command.downgrade(cfg, previous)
        assert TABLE not in inspect(engine).get_table_names()

        command.upgrade(cfg, REVISION)
        assert TABLE in inspect(engine).get_table_names()
    finally:
        engine.dispose()
