"""The refresh times come and go, and MCP sources keep being read (#778)."""

import json
import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text


def test_source_refresh_upgrade_and_downgrade(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)
    names = {"refresh_minutes", "next_refresh_at", "failures"}

    def columns() -> set[str]:
        return {c["name"] for c in inspect(engine).get_columns("knowledge_source")}

    try:
        command.upgrade(cfg, "0112_source_refresh")
        assert names <= columns()
        command.downgrade(cfg, "0104_external_run_delivery")
        assert not names & columns()

        workspace = uuid.uuid4().hex
        rows = {
            "ready": ("mcp", "sync_and_index", {"index_status": "ready"}, 90),
            "default": ("mcp", "sync_and_index", {"index_status": "error"}, None),
            "off": ("mcp", "sync_and_index", {"index_status": "disabled"}, 90),
            "live": ("mcp", "live_query", {}, None),
            "repo": ("repo", "sync_and_index", {}, 90),
        }
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO workspace (id, name, slug, settings) VALUES (:id, 'W', 'w', '{}')"
                ),
                {"id": workspace},
            )
            for name, (kind, mode, config, minutes) in rows.items():
                conn.execute(
                    text(
                        "INSERT INTO knowledge_source (id, workspace_id, kind, name, uri, "
                        "sync_mode, config, freshness_sla_minutes) "
                        "VALUES (:id, :ws, :kind, :name, :name, :mode, :config, :minutes)"
                    ),
                    {
                        "id": uuid.uuid4().hex,
                        "ws": workspace,
                        "kind": kind,
                        "name": name,
                        "mode": mode,
                        "config": json.dumps(config),
                        "minutes": minutes,
                    },
                )
        command.upgrade(cfg, "0112_source_refresh")
        with engine.connect() as conn:
            found = {
                row.name: (row.refresh_minutes, row.next_refresh_at is not None, row.failures)
                for row in conn.execute(text("SELECT * FROM knowledge_source"))
            }
        by_hand = (None, False, 0)
        assert found == {
            "ready": (90, True, 0),
            "default": (30, True, 0),
            "off": by_hand,
            "live": by_hand,
            "repo": by_hand,
        }
    finally:
        engine.dispose()
