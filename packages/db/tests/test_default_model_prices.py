"""Every model SCF uses by default has a price (#1074)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from scf_agent.providers.config import _DEFAULT_MODEL
from scf_agent.providers.pricing import MODEL_PRICING
from scf_agent.providers.router import DEFAULT_TIER_MODELS
from scf_obs.cost.models import ModelPrice
from scf_obs.cost.pricing import DbPriceBook

DB_ROOT = Path(__file__).resolve().parent.parent


def _defaults() -> set[tuple[str, str]]:
    tiers = {(str(p), m) for p, models in DEFAULT_TIER_MODELS.items() for m in models.values()}
    single = {(str(p), m) for p, m in _DEFAULT_MODEL.items() if m}
    # A local CLI bills a subscription: it is unpriced on purpose, and shown as such.
    return {(p, m) for p, m in tiers | single if not m.startswith("local-cli")}


def test_every_default_model_has_the_same_price_in_the_table_and_the_code(tmp_path: Path) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")

    engine = create_engine(url)
    try:
        book = DbPriceBook(sessionmaker(engine))
        defaults = _defaults()
        assert {("anthropic", "claude-sonnet-5-5"), ("openai", "gpt-6.1-sol")} <= defaults
        now = datetime.now(UTC)

        def resolve(provider: str, model: str) -> ModelPrice | None:
            return book.resolve(
                workspace_id=uuid4(), provider=provider, model=model, kind="completion", at=now
            )

        for provider, model in sorted(defaults):
            price = resolve(provider, model)
            assert price is not None, f"{provider}/{model} is a default model without a price"
            sent, got = MODEL_PRICING[model]
            assert (price.prompt_usd_per_1k * 1000, price.completion_usd_per_1k * 1000) == (
                Decimal(str(sent)),
                Decimal(str(got)),
            ), model
            # A provider may name the dated snapshot that answered.
            assert resolve(provider, f"{model}-2026-10-01") == price
        assert resolve("openai", "gpt-6.1-sol-mini") is None
    finally:
        engine.dispose()
