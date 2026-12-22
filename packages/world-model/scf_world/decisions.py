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
from collections.abc import Container, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal

from scf_world.ledger import FactData, InvalidatedReason, Layer, dedup_key, normalise_value
from scf_world.time import WorldBound, bucket_start, period_end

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
    *,
    same: Container[uuid.UUID] = (),
) -> DriftReport:
    """Report drift for ``fact_rows`` (successors keyed by superseded id).

    Those in ``same`` are still stated as they were, by a live copy.
    """
    successor_of = successors or {}
    items: list[DriftItem] = []
    for fact in fact_rows:
        if fact.invalidated_at is None or fact.id in same:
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

    Its source, quotes, confidence and layer are not part of that. ``by_phrase`` goes by its
    words alone, not by the relation or the value they were read as.
    """
    statement = replace(fact.to_statement(), layer=Layer.OPEN)
    if by_phrase:
        statement = replace(statement, predicate_key=None, value_norm=None)
    return dedup_key(statement)


def _more_exact(was: WorldBound, now: WorldBound) -> bool:
    """Whether ``now`` lies in the period that ``was`` names."""
    if was.instant is None or now.instant is None or was.end_after_period != now.end_after_period:
        return False
    if was.end_after_period:  # both are the moment after a period
        starts = bucket_start(was.instant - timedelta(microseconds=1), was.precision)
        return starts < now.instant <= was.instant
    return was.instant <= now.instant < period_end(was.instant, was.precision)


def says_otherwise(was: FactData, now: FactData) -> bool:
    """Whether ``now`` says something else than ``was``, both about things as merged now.

    A fact that only got a relation of the vocabulary keeps its words, so those are compared.
    A date that was only made more exact, such as 2024-03 for 2024, says the same, and so do
    the same words that were only read again as a value of the relation's type (#769).
    """
    if normalise_value(was.value or "") == normalise_value(now.value or ""):
        now = replace(now, value_norm=was.value_norm)
    if _more_exact(was.from_bound, now.from_bound):
        now = replace(now, valid_from=was.valid_from)
    if _more_exact(was.to_bound, now.to_bound):
        now = replace(now, valid_to=was.valid_to)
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
