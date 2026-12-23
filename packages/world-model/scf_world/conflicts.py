"""Contradictions, computed on read from the live fact set.

Pure module — no I/O. Two live values of a functional relation for one
subject (or of an inverse-functional relation for one object) whose world
intervals overlap are a conflict; a clean succession is not. For STATE
relations, pairs whose ordering is unknowable (an unknown start) are
reported by temporal closing as unordered successions instead, so they
are skipped here; closing never runs for other kinds, so unknown-start
pairs of eternal/event relations are reported here as overlaps.

:func:`structural_conflicts` finds what the vocabulary rules out whatever the dates: a
relation both ways, from a thing to itself, about the wrong kind of thing, and a thing of
two kinds that exclude each other (#768). A plan never counts.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from scf_world.identity import ancestors, classes_disjoint
from scf_world.ledger import (
    ClassDef,
    FactData,
    Layer,
    RelationDef,
    RelationKind,
    normalise_phrase,
    value_key,
)
from scf_world.time import intervals_overlap


@dataclass(frozen=True)
class Conflict:
    """One contradiction a person should look at."""

    kind: str
    predicate_key: str | None
    subject_id: uuid.UUID | None
    object_id: uuid.UUID | None
    fact_ids: tuple[uuid.UUID, ...]
    detail: str

    @property
    def key(self) -> str:
        """Stands for this contradiction between these facts: others have another."""
        said = (self.kind, self.predicate_key, self.subject_id, self.object_id, self.detail)
        return hashlib.sha256(
            "|".join(str(part) for part in (*said, *sorted(map(str, self.fact_ids)))).encode()
        ).hexdigest()


def predicate_identity(fact: FactData) -> str:
    """Grouping identity of a fact's predicate (key, else normalised phrase)."""
    return fact.predicate_key or f"phrase:{normalise_phrase(fact.phrase)}"


def value_identity(fact: FactData) -> tuple[str, str]:
    """Grouping identity of a fact's object side (entity or literal)."""
    if fact.object_id is not None:
        return ("entity", str(fact.object_id))
    return ("value", value_key(fact.value, fact.value_norm))


def _overlapping_pairs(
    group: list[FactData], *, differ: str, skip_unknown: bool, tick: Callable[[], object]
) -> list[tuple[FactData, FactData]]:
    pairs: list[tuple[FactData, FactData]] = []
    ordered = sorted(group, key=lambda f: str(f.id))
    for i, a in enumerate(ordered):
        tick()
        for b in ordered[i + 1 :]:
            if skip_unknown and (a.valid_from is None or b.valid_from is None):
                continue  # unorderable STATE pair: temporal closing reports it
            same = (
                value_identity(a) == value_identity(b)
                if differ == "value"
                else a.subject_id == b.subject_id
            )
            if same:
                continue
            if intervals_overlap(a.valid_from, a.valid_to, b.valid_from, b.valid_to):
                pairs.append((a, b))
    return pairs


def functional_conflicts(
    facts: Sequence[FactData],
    relations: Mapping[str, RelationDef] | Sequence[RelationDef],
    *,
    tick: Callable[[], object] = lambda: None,
) -> list[Conflict]:
    """Overlapping distinct values of functional (inverse-) relations.

    ``tick`` is called as it goes, so that a caller with a time limit can raise.
    """
    by_key: Mapping[str, RelationDef] = (
        relations
        if isinstance(relations, Mapping)
        else {relation.key: relation for relation in relations}
    )
    live = [
        fact
        for fact in facts
        if fact.invalidated_at is None
        and fact.mood is None
        and fact.predicate_key is not None
        and fact.predicate_key in by_key
    ]

    conflicts: list[Conflict] = []
    functional_groups: dict[tuple[uuid.UUID, str], list[FactData]] = {}
    inverse_groups: dict[tuple[tuple[str, str], str], list[FactData]] = {}
    for fact in live:
        relation = by_key[fact.predicate_key or ""]
        predicate = predicate_identity(fact)
        if relation.functional:
            functional_groups.setdefault((fact.subject_id, predicate), []).append(fact)
        if relation.inverse_functional:
            inverse_groups.setdefault((value_identity(fact), predicate), []).append(fact)

    for (subject_id, _), group in sorted(
        functional_groups.items(), key=lambda item: (str(item[0][0]), item[0][1])
    ):
        for a, b in _overlapping_pairs(
            group,
            differ="value",
            skip_unknown=by_key[group[0].predicate_key or ""].kind is RelationKind.STATE,
            tick=tick,
        ):
            conflicts.append(
                Conflict(
                    kind="functional_overlap",
                    predicate_key=a.predicate_key,
                    subject_id=subject_id,
                    object_id=None,
                    fact_ids=tuple(sorted((a.id, b.id), key=str)),
                    detail=(
                        f"two values of functional relation {a.predicate_key!r} "
                        "hold at the same world time"
                    ),
                )
            )
    for (object_identity, _), group in sorted(
        inverse_groups.items(), key=lambda item: (item[0][0][1], item[0][1])
    ):
        for a, b in _overlapping_pairs(
            group,
            differ="subject",
            skip_unknown=by_key[group[0].predicate_key or ""].kind is RelationKind.STATE,
            tick=tick,
        ):
            conflicts.append(
                Conflict(
                    kind="inverse_functional_overlap",
                    predicate_key=a.predicate_key,
                    subject_id=None,
                    object_id=a.object_id if object_identity[0] == "entity" else None,
                    fact_ids=tuple(sorted((a.id, b.id), key=str)),
                    detail=(
                        f"two subjects of inverse-functional relation "
                        f"{a.predicate_key!r} hold at the same world time"
                    ),
                )
            )
    return conflicts


def structural_conflicts(
    facts: Sequence[FactData],
    relations: Mapping[str, RelationDef],
    classes: Mapping[str, ClassDef],
    *,
    kinds: Mapping[uuid.UUID, str | None],
    said: Mapping[uuid.UUID, str],
    tick: Callable[[], object] = lambda: None,
) -> list[Conflict]:
    """What the vocabulary rules out among ``facts``.

    ``kinds`` is each thing's kind, and ``said`` the kind that a fact gives its subject.
    """
    found: list[Conflict] = []
    live = sorted(
        (fact for fact in facts if fact.invalidated_at is None and fact.mood is None),
        key=lambda fact: str(fact.id),
    )

    def add(kind: str, detail: str, *about: FactData, object_id: uuid.UUID | None = None) -> None:
        found.append(
            Conflict(
                kind=kind,
                predicate_key=about[0].predicate_key,
                subject_id=about[0].subject_id,
                object_id=object_id,
                fact_ids=tuple(fact.id for fact in about),
                detail=detail,
            )
        )

    back: dict[tuple[str, uuid.UUID, uuid.UUID], list[FactData]] = {}
    for fact in live:
        tick()
        relation = relations.get(fact.predicate_key or "")
        if relation is None:
            continue
        if fact.layer is not Layer.DERIVED:  # what follows from it is as wrong
            for end, wanted in (
                (fact.subject_id, relation.domain_class),
                (fact.object_id, relation.range_class),
            ):
                kind = kinds.get(end) if end is not None else None
                if kind is None or wanted is None or wanted == "value" or wanted not in classes:
                    continue
                if wanted not in ancestors(kind, classes):
                    add("wrong_kind", f"{relation.label!r} needs a {wanted}, not a {kind}", fact)
        if fact.object_id is None:
            continue
        if relation.irreflexive and fact.object_id == fact.subject_id:
            add("self", f"nothing {relation.label!r} itself", fact, object_id=fact.object_id)
        elif relation.asymmetric:
            for other in back.get((relation.key, fact.object_id, fact.subject_id), ()):
                if intervals_overlap(
                    fact.valid_from, fact.valid_to, other.valid_from, other.valid_to
                ):
                    detail = f"{relation.label!r} holds both ways at the same world time"
                    add("both_ways", detail, other, fact, object_id=other.object_id)
            back.setdefault((relation.key, fact.subject_id, fact.object_id), []).append(fact)

    by_thing: dict[uuid.UUID, list[FactData]] = {}
    for fact in live:
        tick()
        if fact.id not in said:
            continue
        kind, mine = kinds.get(fact.subject_id), said[fact.id]
        others = by_thing.setdefault(fact.subject_id, [])
        excluded = [other for other in others if classes_disjoint(said[other.id], mine, classes)]
        for other in excluded:
            detail = f"nothing is both a {said[other.id]} and a {mine}"
            add("exclusive_kinds", detail, other, fact)
        if kind is not None and not excluded and classes_disjoint(kind, mine, classes):
            add("exclusive_kinds", f"nothing is both a {kind} and a {mine}", fact)
        others.append(fact)
    return found


__all__ = [
    "Conflict",
    "functional_conflicts",
    "predicate_identity",
    "structural_conflicts",
    "value_identity",
]
