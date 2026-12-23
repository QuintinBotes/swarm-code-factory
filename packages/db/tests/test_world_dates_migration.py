"""Migration 0102: a document's own date and the day a fact was known true on (#764)."""

from __future__ import annotations

import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

DB_ROOT = Path(__file__).resolve().parent.parent
DATES = {"doc_date", "doc_date_precision", "doc_date_words"}


def test_migration_0102_adds_the_dates_and_changes_no_fact(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0102_world_dates")
    command.downgrade(cfg, "0105_external_runner_opt_in")

    engine = create_engine(url)

    def columns(table: str) -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns(table)}

    try:
        assert not {"known_on", "known_on_precision"} & columns("world_fact")
        assert not DATES & columns("world_document")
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
        command.upgrade(cfg, "0102_world_dates")
        assert columns("world_document") >= DATES
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT value, known_on, known_on_precision FROM world_fact")
            ).one()
        assert tuple(row) == ("40", None, "unknown")
    finally:
        engine.dispose()
