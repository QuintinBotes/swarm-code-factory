"""Migration 0126: older rows stay valid when cached tokens get columns (#1076)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

DB_ROOT = Path(__file__).resolve().parent.parent


def test_older_rows_keep_their_cost_and_a_changed_price_is_left_alone(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0126_cached_token_prices")
    command.downgrade(cfg, "0125_default_model_prices")

    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO cost_event (id, workspace_id, kind, provider, model, "
                    "prompt_tokens, completion_tokens, cost_usd, request_id, occurred_at, "
                    "created_at, updated_at) VALUES (:id, :ws, 'completion', 'anthropic', 'm', "
                    "100, 10, 0.5, 'r', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {"id": "a" * 32, "ws": "b" * 32},
            )
            conn.execute(
                text("UPDATE model_price SET prompt_usd_per_1k = 0.001 WHERE model = 'gpt-6.1-sol'")
            )
        command.upgrade(cfg, "0126_cached_token_prices")
        with engine.connect() as conn:
            event = conn.execute(
                text(
                    "SELECT prompt_tokens, cache_read_tokens, cache_write_tokens, cost_usd "
                    "FROM cost_event"
                )
            ).one()
            assert tuple(event) == (100, 0, 0, 0.5)
            prices = conn.execute(
                text(
                    "SELECT model, cache_read_usd_per_1k, cache_write_usd_per_1k FROM model_price "
                    "WHERE model IN ('claude-sonnet-5-5', 'gpt-6.1-sol') ORDER BY model"
                )
            ).all()
            # The operator's own price has no cache price: the stated rule applies to it.
            assert [tuple(row) for row in prices] == [
                ("claude-sonnet-5-5", 0.0001, 0.0025),
                ("gpt-6.1-sol", None, None),
            ]
    finally:
        engine.dispose()
