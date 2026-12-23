"""model_price: a global price for each default model that had none (#1074)

Without one a default model's use was recorded at zero cost, so no budget counted it.
USD per 1,000 tokens, read on 2026-12-23 from the providers' own pages:

* https://platform.claude.com/docs/en/about-claude/pricing
* https://developers.openai.com/api/docs/pricing (standard tier, short context)

shortcut: one rate a model. The table has no cache or long-prompt rates, so cached
tokens and the higher rate of very long prompts (claude-haiku-5-5 above 100K tokens,
gpt-6 above 272K) are not priced; add columns when the ledger records those tokens.

Revision ID: 0125_default_model_prices
Revises: 0124_world_scenario
Create Date: 2026-12-23
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

import sqlalchemy as sa
from alembic import op

import scf_db.models  # noqa: F401  (registers all models on Base.metadata)
from scf_db.base import Base

# revision identifiers, used by Alembic.
revision: str = "0125_default_model_prices"
down_revision: str | None = "0124_world_scenario"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: (provider, model, prompt_usd_per_1k, completion_usd_per_1k)
_PRICES = (
    ("anthropic", "claude-sonnet-5-5", "0.002", "0.01"),
    ("anthropic", "claude-opus-5-5", "0.004", "0.02"),
    ("openai", "gpt-6.1-sol", "0.002", "0.01"),
    ("openai", "gpt-6-astra", "0.01", "0.05"),
)
#: Before the upgrade, so ``scf cost reprice`` can price what was recorded at zero.
_EFFECTIVE_FROM = datetime(2026, 10, 1, tzinfo=UTC)


def upgrade() -> None:
    bind = op.get_bind()
    prices = Base.metadata.tables["model_price"]
    now = datetime.now(UTC)
    for provider, model, prompt, completion in _PRICES:
        priced = bind.execute(
            sa.select(prices.c.id).where(
                prices.c.workspace_id.is_(None),
                prices.c.provider == provider,
                prices.c.model == model,
            )
        ).first()
        if priced is None:
            bind.execute(
                prices.insert().values(
                    id=uuid.uuid4(),
                    workspace_id=None,
                    provider=provider,
                    model=model,
                    kind="completion",
                    prompt_usd_per_1k=Decimal(prompt),
                    completion_usd_per_1k=Decimal(completion),
                    currency="USD",
                    effective_from=_EFFECTIVE_FROM,
                    created_at=now,
                    updated_at=now,
                )
            )


def downgrade() -> None:
    """The price rows stay: cost events may name them."""
