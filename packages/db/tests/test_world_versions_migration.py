"""Migration 0087: a document can be deleted, and a fact withdrawn as unstated (#761)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

DB_ROOT = Path(__file__).resolve().parent.parent


def test_migration_0087_adds_deletion_and_the_reason_unstated_and_back(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0087_world_document_versions")
    command.downgrade(cfg, "0086_world_removal")

    withdraw = text(
        "UPDATE world_fact SET invalidated_reason = 'unstated', invalidated_at = '2026-01-01'"
    )
    engine = create_engine(url)

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("world_document")}

    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO world_fact (id, workspace_id, subject_id, phrase, value, layer, "
                    "qualifiers, confidence, valid_from_precision, valid_to_precision, "
                    "end_derived, end_after_period, source_kind, actor, dedup_key, created_at, "
                    "updated_at) VALUES (:id, :id, :id, 'headcount', '40', 'open', '{}', 1.0, "
                    "'unknown', 'unknown', 0, 0, 'document', 'scf:reading', 'k', "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {"id": uuid.UUID(int=1).hex},
            )
        assert not {"deleted_at", "deleted_by"} & columns()
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(withdraw)

        command.upgrade(cfg, "0087_world_document_versions")
        assert {"deleted_at", "deleted_by"} <= columns()
        with engine.begin() as conn:
            conn.execute(withdraw)

        command.downgrade(cfg, "0086_world_removal")
        with engine.connect() as conn:
            row = conn.execute(text("SELECT value, invalidated_reason FROM world_fact")).one()
        assert tuple(row) == ("40", "retracted")
    finally:
        engine.dispose()
