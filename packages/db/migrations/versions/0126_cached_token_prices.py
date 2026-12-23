"""cost_event, model_price: cached prompt tokens and what they cost (#1076)

``cost_event`` gains the part of ``prompt_tokens`` read from and written to a provider's
prompt cache. Older rows have 0 of both and keep their cost: what they left out was
never recorded. ``model_price`` gains the two prices; NULL is unknown, and
``scf_obs.cost.pricing.compute_cost`` states what is charged then.

SCF's own global rows get the prices the providers' pages gave on 2026-12-23, USD per
1,000 tokens, where the prompt price is still the list price:

* https://platform.claude.com/docs/en/about-claude/pricing (writes: the 5-minute cache)
* https://developers.openai.com/api/docs/pricing (writes: the 30-minute cache)

Revision ID: 0126_cached_token_prices
Revises: 0125_default_model_prices
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0126_cached_token_prices"
down_revision: str | None = "0125_default_model_prices"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: (provider, model, prompt, cache read, cache write); OpenAI charges no write before GPT-5.6.
_PRICES = (
    ("anthropic", "claude-opus-5-5", "0.004", "0.0002", "0.005"),
    ("anthropic", "claude-sonnet-5-5", "0.002", "0.0001", "0.0025"),
    ("anthropic", "claude-haiku-5-5", "0.0001", "0.00001", "0.000125"),
    ("anthropic", "claude-opus-4-1", "0.015", "0.0015", "0.01875"),
    ("anthropic", "claude-sonnet-4-5", "0.003", "0.0003", "0.00375"),
    ("anthropic", "claude-haiku-4-5", "0.001", "0.0001", "0.00125"),
    ("openai", "gpt-6-astra", "0.01", "0.001", "0.0125"),
    ("openai", "gpt-6.1-sol", "0.002", "0.0001", "0.0025"),
    ("openai", "gpt-6-luna", "0.0001", "0.00001", "0.000125"),
    ("openai", "gpt-4o", "0.0025", "0.00125", "0.0025"),
    ("openai", "gpt-4o-mini", "0.00015", "0.000075", "0.00015"),
)


def _new_columns() -> list[tuple[str, sa.Column]]:
    return [
        *(
            ("cost_event", sa.Column(name, sa.Integer(), server_default="0", nullable=False))
            for name in ("cache_read_tokens", "cache_write_tokens")
        ),
        *(
            ("model_price", sa.Column(name, sa.Numeric(14, 8), nullable=True))
            for name in ("cache_read_usd_per_1k", "cache_write_usd_per_1k")
        ),
    ]


def _has(table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table, column in _new_columns():
        if not _has(table, column.name):  # a fresh chain's baseline already has it
            op.add_column(table, column)

    prices = Base.metadata.tables["model_price"]
    for provider, model, prompt, read, write in _PRICES:
        op.execute(
            prices.update()
            .where(
                prices.c.workspace_id.is_(None),
                prices.c.provider == provider,
                prices.c.model == model,
                prices.c.prompt_usd_per_1k == Decimal(prompt),
                prices.c.cache_read_usd_per_1k.is_(None),
                prices.c.cache_write_usd_per_1k.is_(None),
            )
            .values(cache_read_usd_per_1k=Decimal(read), cache_write_usd_per_1k=Decimal(write))
        )


def downgrade() -> None:
    for table, column in _new_columns():
        if _has(table, column.name):
            op.drop_column(table, column.name)
