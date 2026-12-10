"""Migration 0087: budgets per repository and change, and for automatic runs (#626)."""

from __future__ import annotations

import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

DB_ROOT = Path(__file__).resolve().parent.parent
_ADDED = {"repository", "automatic_only", "on_breach"}


def test_migration_0087_keeps_the_budgets_there_were(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    engine = create_engine(url)

    command.upgrade(cfg, "0087_budget_scopes")
    command.downgrade(cfg, "0082_incident_persistence")
    assert not _ADDED & {c["name"] for c in inspect(engine).get_columns("budget")}
    with engine.begin() as db:
        db.execute(
            text(
                "INSERT INTO budget (id, workspace_id, name, scope, period, amount)"
                " VALUES (:id, :ws, 'old', 'workspace', 'monthly', 10)"
            ),
            {"id": uuid.uuid4().hex, "ws": uuid.uuid4().hex},
        )

    command.upgrade(cfg, "0087_budget_scopes")
    with engine.begin() as db:
        row = db.execute(text("SELECT name, scope, automatic_only, on_breach FROM budget")).one()
        assert tuple(row) == ("old", "workspace", 0, "pause")
        db.execute(text("UPDATE budget SET scope = 'repository', repository = 'acme/app'"))

    command.downgrade(cfg, "0082_incident_persistence")
    with engine.connect() as db:
        # A cap on one repository must not turn into one on the whole workspace.
        assert db.execute(text("SELECT count(*) FROM budget")).scalar() == 0
    engine.dispose()
