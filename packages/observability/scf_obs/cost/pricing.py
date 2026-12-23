"""Price resolution + exact cost computation (F38 §4).

Resolution rule (spec AC4): newest ``effective_from <= occurred_at``, preferring
a workspace-override row over the global (``workspace_id IS NULL``) default.

Conformance note: the slice doc sketches an async ``PriceBook``; the foundation
uses synchronous SQLAlchemy sessions throughout ``apps/api`` / ``scf_db``, so
the Protocol here is sync (same deviation every DB-backed slice made).
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Protocol, runtime_checkable
from uuid import UUID

from scf_obs.cost.models import ModelPrice, ModelUsage

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

__all__ = ["DbPriceBook", "InMemoryPriceBook", "PriceBook", "compute_cost"]

#: A provider may answer as a dated snapshot of the model it was asked for.
_SNAPSHOT = re.compile(r"-\d{4}-?\d{2}-?\d{2}$")
_ONE_K = Decimal(1000)
_UNKNOWN_WRITE_RATE = Decimal("1.25")
_CENTI_MICRO = Decimal("0.00000001")  # numeric(14,8) scale


def compute_cost(usage: ModelUsage, price: ModelPrice | None) -> Decimal:
    """Each kind of token at its own price per 1k.

    ``prompt_tokens`` includes the cached ones; only the rest pays the prompt price.
    Without a cache price of its own, a read pays the prompt price and a write 1.25
    times it, the most the providers charge for the caches SCF uses: too high rather
    than too low.

    ``price=None`` -> ``Decimal(0)`` (the caller marks ``priced=False`` and
    increments ``scf_unpriced_model_total`` — a gap is visible, never silent).
    """
    if price is None:
        return Decimal(0)
    read, write = price.cache_read_usd_per_1k, price.cache_write_usd_per_1k
    if read is None:
        read = price.prompt_usd_per_1k
    if write is None:
        write = price.prompt_usd_per_1k * _UNKNOWN_WRITE_RATE
    uncached = max(usage.prompt_tokens - usage.cache_read_tokens - usage.cache_write_tokens, 0)
    cost = (
        uncached * price.prompt_usd_per_1k
        + usage.cache_read_tokens * read
        + usage.cache_write_tokens * write
        + usage.completion_tokens * price.completion_usd_per_1k
    ) / _ONE_K
    return cost.quantize(_CENTI_MICRO, rounding=ROUND_HALF_UP)


@runtime_checkable
class PriceBook(Protocol):
    """Resolves the price row in force for a call (spec AC4)."""

    def resolve(
        self,
        *,
        workspace_id: UUID,
        provider: str,
        model: str,
        kind: str,
        at: datetime,
    ) -> ModelPrice | None: ...


class InMemoryPriceBook:
    """Deterministic in-memory price book (tests + no-DB contexts)."""

    def __init__(self, prices: list[ModelPrice] | None = None) -> None:
        self._prices: list[ModelPrice] = list(prices or [])

    def add(self, price: ModelPrice) -> None:
        self._prices.append(price)

    def resolve(
        self,
        *,
        workspace_id: UUID,
        provider: str,
        model: str,
        kind: str,
        at: datetime,
    ) -> ModelPrice | None:
        candidates = [
            p
            for p in self._prices
            if p.provider == provider
            and p.model == model
            and p.kind == kind
            and p.effective_from <= at
            and p.workspace_id in (None, workspace_id)
        ]
        if not candidates:
            return None
        # Workspace override beats global; then newest effective_from wins.
        candidates.sort(key=lambda p: (p.workspace_id is not None, p.effective_from))
        return candidates[-1]


class DbPriceBook:
    """Price book over the durable ``model_price`` table (scf_db).

    A dated snapshot without a price of its own has its model's.
    """

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def resolve(
        self,
        *,
        workspace_id: UUID,
        provider: str,
        model: str,
        kind: str,
        at: datetime,
    ) -> ModelPrice | None:
        from sqlalchemy import or_, select

        from scf_db.models.cost import ModelPrice as ModelPriceRow

        with self._session_factory() as session:
            stmt = (
                select(ModelPriceRow)
                .where(
                    ModelPriceRow.provider == provider,
                    ModelPriceRow.model.in_({model, _SNAPSHOT.sub("", model)}),
                    ModelPriceRow.kind == kind,
                    ModelPriceRow.effective_from <= at,
                    or_(
                        ModelPriceRow.workspace_id == workspace_id,
                        ModelPriceRow.workspace_id.is_(None),
                    ),
                )
                # Its own price first; workspace override beats global; then newest.
                .order_by(
                    (ModelPriceRow.model == model).desc(),
                    ModelPriceRow.workspace_id.is_(None).asc(),
                    ModelPriceRow.effective_from.desc(),
                )
                .limit(1)
            )
            row = session.scalars(stmt).first()
            if row is None:
                return None
            return ModelPrice(
                id=row.id,
                workspace_id=row.workspace_id,
                provider=row.provider,
                model=row.model,
                kind=row.kind.value if hasattr(row.kind, "value") else row.kind,
                prompt_usd_per_1k=row.prompt_usd_per_1k,
                completion_usd_per_1k=row.completion_usd_per_1k,
                cache_read_usd_per_1k=row.cache_read_usd_per_1k,
                cache_write_usd_per_1k=row.cache_write_usd_per_1k,
                currency=row.currency,
                effective_from=row.effective_from,
            )
