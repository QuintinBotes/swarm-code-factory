"""Decision drift: what has changed since a decision rested on its facts.

Pure module — no I/O. Because facts are immutable, what was believed is
exactly the referenced rows; drift is each row's status now: ``unchanged``
while live, ``invalidated`` with its reason, or ``superseded`` naming the
successor fact.

Drift is any new row. :func:`says_otherwise` tells whether it matters to the people who
decided: a stronger quote or another confidence is a new row that says the same.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from scf_world.ledger import FactData, InvalidatedReason, Layer, dedup_key

DriftStatus = Literal["unchanged", "invalidated", "superseded"]


@dataclass(frozen=True)
class DriftItem:
    """One rested-on fact's current standing."""

    fact_id: uuid.UUID
    status: DriftStatus
    reason: str | None = None
    superseded_by: uuid.UUID | None = None


@dataclass(frozen=True)
class DriftReport:
    """Every rested-on fact's standing, and whether any drifted."""

    items: tuple[DriftItem, ...]
    drifted: bool


def drift(
    fact_rows: Sequence[FactData],
    successors: Mapping[uuid.UUID, uuid.UUID] | None = None,
) -> DriftReport:
    """Report drift for ``fact_rows`` (successors keyed by superseded id)."""
    successor_of = successors or {}
    items: list[DriftItem] = []
    for fact in fact_rows:
        if fact.invalidated_at is None:
            items.append(DriftItem(fact_id=fact.id, status="unchanged"))
        elif fact.invalidated_reason is InvalidatedReason.SUPERSEDED:
            items.append(
                DriftItem(
                    fact_id=fact.id,
                    status="superseded",
                    superseded_by=successor_of.get(fact.id),
                )
            )
        else:
            items.append(
                DriftItem(
                    fact_id=fact.id,
                    status="invalidated",
                    reason=(
                        fact.invalidated_reason.value
                        if fact.invalidated_reason is not None
                        else None
                    ),
                )
            )
    return DriftReport(
        items=tuple(items), drifted=any(item.status != "unchanged" for item in items)
    )


@dataclass(frozen=True)
class FactChange:
    """A rested-on fact that no longer says what it said."""

    was: FactData
    #: What stands in its place; ``None`` when nothing does.
    now: FactData | None
    since: datetime


def says(fact: FactData, *, by_phrase: bool = False) -> str:
    """A key for what ``fact`` says: its subject, relation, value, mood and dates.

    Its source, quotes, confidence and layer are not part of that.
    """
    statement = replace(fact.to_statement(), layer=Layer.OPEN)
    return dedup_key(replace(statement, predicate_key=None) if by_phrase else statement)


def says_otherwise(was: FactData, now: FactData) -> bool:
    """Whether ``now`` says something else than ``was``, both about things as merged now.

    A fact that only got a relation of the vocabulary keeps its words, so those are compared.
    """
    by_phrase = (was.predicate_key is None) != (now.predicate_key is None)
    return says(was, by_phrase=by_phrase) != says(now, by_phrase=by_phrase)


__all__ = [
    "DriftItem",
    "DriftReport",
    "DriftStatus",
    "FactChange",
    "drift",
    "says",
    "says_otherwise",
]
