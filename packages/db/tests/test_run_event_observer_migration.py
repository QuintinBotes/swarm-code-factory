"""Events stored before the observer column read back as SCF's own (#204)."""

from __future__ import annotations

import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text


def test_events_written_before_the_column_read_back_as_scf(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("agent_run_event")}

    try:
        command.upgrade(cfg, "0100_run_event_observer")
        command.downgrade(cfg, "0096_repair_items")
        assert "observed_by" not in columns()
        row = {"id": uuid.uuid4().hex, "ws": uuid.uuid4().hex, "run": uuid.uuid4().hex}
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO agent_run_event (id, workspace_id, run_id, seq, type, "
                    "enforcement, summary, payload, ts, created_at, updated_at) VALUES (:id, :ws, "
                    ":run, 1, 'agent.message', 'observed', 's', '{}', '2026-01-01', "
                    "'2026-01-01', '2026-01-01')"
                ),
                row,
            )
        command.upgrade(cfg, "0100_run_event_observer")
        with engine.connect() as conn:
            stored = conn.execute(text("SELECT observed_by FROM agent_run_event")).scalar_one()
        assert stored == "forge"
    finally:
        engine.dispose()
