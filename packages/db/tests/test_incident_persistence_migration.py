"""Migration 0081: the columns an incident is read back from, and delivery ids (#613)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

DB_ROOT = Path(__file__).resolve().parent.parent
_ADDED = {"repo_id", "context", "retry_count"}


def _schema(url: str) -> tuple[set[str], set[str], dict[str, Any]]:
    engine = create_engine(url)
    try:
        inspector = inspect(engine)
        tables = ("incident", "remediation_plan")
        incident, plan = ({c["name"] for c in inspector.get_columns(t)} for t in tables)
        indexes = inspector.get_indexes("incident_alert")
        return incident, plan, {str(i["name"]): i["column_names"] for i in indexes}
    finally:
        engine.dispose()


def test_migration_0081_adds_and_drops_what_an_incident_is_read_from(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    unique = "uq_incident_alert_delivery"

    command.upgrade(cfg, "0081_incident_persistence")
    incident, plan, indexes = _schema(url)
    assert incident >= _ADDED and "offending_step_ids" in plan
    assert indexes[unique] == ["workspace_id", "provider", "delivery_id"]

    command.downgrade(cfg, "0080_source_chunk_counts")
    incident, plan, indexes = _schema(url)
    assert not _ADDED & incident and "offending_step_ids" not in plan
    assert indexes[unique] == ["provider", "delivery_id"]

    command.upgrade(cfg, "0081_incident_persistence")
    incident, plan, indexes = _schema(url)
    assert incident >= _ADDED and "offending_step_ids" in plan
    assert indexes[unique] == ["workspace_id", "provider", "delivery_id"]
