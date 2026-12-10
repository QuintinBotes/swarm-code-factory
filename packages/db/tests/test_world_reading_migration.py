"""Migration 0085: quotes gain the document they came from, and the cheap models a price (#760)."""

from __future__ import annotations

import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

DB_ROOT = Path(__file__).resolve().parent.parent
BEFORE = "0082_incident_persistence"


def test_migration_0085_keeps_the_quotes_and_prices_each_model_once(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0085_world_reading")
    command.downgrade(cfg, BEFORE)

    engine = create_engine(url)
    try:
        assert not {"world_document", "world_allowance"} & set(inspect(engine).get_table_names())
        with engine.begin() as conn:
            for number in range(2):  # the same quote twice, as older readings left it
                conn.execute(
                    text(
                        "INSERT INTO world_evidence (id, workspace_id, fact_id, source_ref, "
                        "chunk_index, quote, start_offset, end_offset, created_at, updated_at) "
                        "VALUES (:id, :ws, :fact, 'a.md', 0, 'Acme', 0, 4, "
                        "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    ),
                    {"id": uuid.UUID(int=number).hex, "ws": "a" * 32, "fact": "b" * 32},
                )

        command.upgrade(cfg, "0085_world_reading")
        with engine.connect() as conn:
            quotes = conn.execute(text("SELECT quote, document_id FROM world_evidence")).all()
            assert [tuple(row) for row in quotes] == [("Acme", None)] * 2
            priced = conn.execute(
                text(
                    "SELECT model, count(*) FROM model_price "
                    "WHERE model IN ('claude-haiku-5-5', 'gpt-6-luna') "
                    "GROUP BY model ORDER BY model"
                )
            ).all()
            assert [tuple(row) for row in priced] == [("claude-haiku-5-5", 1), ("gpt-6-luna", 1)]
    finally:
        engine.dispose()
