"""Migration 0086: a fact can be removed for good, and the facts already there stay (#759)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

DB_ROOT = Path(__file__).resolve().parent.parent


def test_migration_0086_lets_a_fact_be_removed_and_back(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0086_world_removal")
    command.downgrade(cfg, "0085_world_reading")

    remove = text("UPDATE world_fact SET invalidated_reason = :why, invalidated_at = :now")
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO world_fact (id, workspace_id, subject_id, phrase, value, layer, "
                    "qualifiers, confidence, valid_from_precision, valid_to_precision, "
                    "end_derived, end_after_period, source_kind, actor, dedup_key, created_at, "
                    "updated_at) VALUES (:id, :id, :id, 'headcount', '40', 'open', '{}', 1.0, "
                    "'unknown', 'unknown', 0, 0, 'person', 'user:x', 'k', CURRENT_TIMESTAMP, "
                    "CURRENT_TIMESTAMP)"
                ),
                {"id": uuid.UUID(int=1).hex},
            )
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(remove, {"why": "removed", "now": "2026-01-01"})

        command.upgrade(cfg, "0086_world_removal")
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(remove, {"why": "nonsense", "now": "2026-01-01"})
        with engine.begin() as conn:
            conn.execute(remove, {"why": "removed", "now": "2026-01-01"})

        command.downgrade(cfg, "0085_world_reading")
        with engine.connect() as conn:
            row = conn.execute(text("SELECT value, invalidated_reason FROM world_fact")).one()
            assert tuple(row) == ("40", "retracted")
            checks = conn.execute(
                text("SELECT sql FROM sqlite_master WHERE name = 'world_fact'")
            ).scalar_one()
            assert "world_fact_object_xor_value" in checks
            live = conn.execute(
                text("SELECT sql FROM sqlite_master WHERE name = 'uq_world_fact_live_dedup'")
            ).scalar_one()
            assert "WHERE" in live.upper()
    finally:
        engine.dispose()
