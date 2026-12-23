"""What is wrong with a workspace's vocabulary: its kinds of things and its relations.

Pure module: no I/O. An entry is checked as it is stored, but a later change elsewhere can
still break it, so this looks at all of them together.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from scf_world.identity import ancestors, classes_disjoint
from scf_world.ledger import SYSTEM_RELATIONS, ClassDef, RelationDef

VALUE = "value"


@dataclass(frozen=True)
class VocabularyProblem:
    """One thing wrong with one entry."""

    problem: Literal["loop", "missing", "inverse", "contradiction", "unused"]
    entry: Literal["class", "relation"]
    key: str
    detail: str


def check_vocabulary(
    classes: Mapping[str, ClassDef],
    relations: Mapping[str, RelationDef],
    *,
    used_classes: Collection[str],
    used_relations: Collection[str],
) -> list[VocabularyProblem]:
    """Every problem, kinds first. ``used_*`` are the keys some thing or live fact has."""
    parents = {key: entry.parent_keys for key, entry in classes.items()}
    above = {
        key: (entry.sub_property_of,) if entry.sub_property_of else ()
        for key, entry in relations.items()
    }
    return [
        *(_class_problems(classes, parents, _named_classes(classes, relations), used_classes)),
        *(_relation_problems(classes, relations, above, used_relations)),
    ]


def _named_classes(
    classes: Mapping[str, ClassDef], relations: Mapping[str, RelationDef]
) -> set[str | None]:
    """The kinds another entry is built on. Being disjoint from one is not using it."""
    return {
        *(parent for entry in classes.values() for parent in entry.parent_keys),
        *(end for entry in relations.values() for end in (entry.domain_class, entry.range_class)),
    }


def _loops(above: Mapping[str, Sequence[str]]) -> Iterator[tuple[str, ...]]:
    """Each set of keys that are all above one another."""
    # Kosaraju: once upwards for an order, once downwards, so the time and the memory grow with
    # the file and not with its square. graphlib finds one loop and stops.
    below: dict[str, list[str]] = {}
    for key, others in above.items():
        for other in others:
            below.setdefault(other, []).append(key)
    order: list[str] = []
    seen: set[str] = set()
    for start in above:
        if start in seen:
            continue
        seen.add(start)
        path = [(start, iter(above[start]))]
        while path:
            key, others_left = path[-1]
            for other in others_left:
                if other in above and other not in seen:
                    seen.add(other)
                    path.append((other, iter(above[other])))
                    break
            else:
                order.append(key)
                path.pop()
    found = []
    placed: set[str] = set()
    for start in reversed(order):
        if start in placed:
            continue
        placed.add(start)
        loop, left = [start], [start]
        while left:
            for key in below.get(left.pop(), ()):
                if key not in placed:
                    placed.add(key)
                    loop.append(key)
                    left.append(key)
        if len(loop) > 1 or start in above[start]:
            found.append(tuple(sorted(loop)))
    yield from sorted(found)


def _class_problems(
    classes: Mapping[str, ClassDef],
    parents: Mapping[str, Sequence[str]],
    named: Collection[str | None],
    used: Collection[str],
) -> Iterator[VocabularyProblem]:
    for loop in _loops(parents):
        yield VocabularyProblem("loop", "class", loop[0], f"Its own ancestor: {', '.join(loop)}.")
    for key, entry in classes.items():
        for other in dict.fromkeys((*entry.parent_keys, *entry.disjoint_with)):
            if other not in classes:
                yield VocabularyProblem("missing", "class", key, f"There is no kind {other!r}.")
        kinds = ancestors(key, classes)
        excluded = {
            (min(one, other), max(one, other))
            for one in kinds
            if one in classes
            for other in classes[one].disjoint_with
            if other in kinds and other != one
        }
        for one, other in sorted(excluded):
            yield VocabularyProblem(
                "contradiction",
                "class",
                key,
                f"Nothing can be one: it is both {one!r} and {other!r}, which nothing is.",
            )
        if key not in used and key not in named:
            yield VocabularyProblem("unused", "class", key, "Nothing is of this kind.")


def _relation_problems(
    classes: Mapping[str, ClassDef],
    relations: Mapping[str, RelationDef],
    above: Mapping[str, Sequence[str]],
    used: Collection[str],
) -> Iterator[VocabularyProblem]:
    named = {
        ref
        for key, entry in relations.items()
        for ref in (entry.inverse_of, entry.sub_property_of)
        if ref != key
    }
    for loop in _loops(above):
        yield VocabularyProblem("loop", "relation", loop[0], f"Above itself: {', '.join(loop)}.")
    for key, entry in relations.items():
        for end in (entry.domain_class, entry.range_class):
            if end not in (None, VALUE) and end not in classes:
                yield VocabularyProblem("missing", "relation", key, f"There is no kind {end!r}.")
        for ref in (entry.inverse_of, entry.sub_property_of):
            if ref is not None and ref not in relations:
                yield VocabularyProblem(
                    "missing", "relation", key, f"There is no relation {ref!r}."
                )
        inverse = relations.get(entry.inverse_of or "")
        if inverse is not None and inverse.inverse_of != key:
            other = repr(inverse.inverse_of) if inverse.inverse_of else "nothing"
            yield VocabularyProblem(
                "inverse",
                "relation",
                key,
                f"It is the inverse of {inverse.key!r}, which is the inverse of {other}.",
            )
        for detail in _contradictions(entry, relations, classes):
            yield VocabularyProblem("contradiction", "relation", key, detail)
        if key not in used and key not in named and key not in SYSTEM_RELATIONS:
            yield VocabularyProblem("unused", "relation", key, "No fact uses it.")


def _contradictions(
    entry: RelationDef, relations: Mapping[str, RelationDef], classes: Mapping[str, ClassDef]
) -> Iterator[str]:
    """Rules of one relation that can't both hold."""
    needs_things = [
        rule
        for rule, given in (
            ("symmetric", entry.symmetric),
            ("transitive", entry.transitive),
            ("an inverse", entry.inverse_of),
        )
        if given
    ]
    if entry.range_class == VALUE and needs_things:
        yield f"It leads to a value, so it can't be {' or '.join(needs_things)}."
    if entry.transitive and (entry.functional or entry.inverse_functional):
        yield "It gives one value at a time, but being transitive gives several."
    general = relations.get(entry.sub_property_of or "")
    if (
        general is not None
        and None not in (entry.range_class, general.range_class)
        and (entry.range_class == VALUE) != (general.range_class == VALUE)
    ):
        yield f"It and {general.key!r}, the relation above it, don't both lead to a value."
    if (
        entry.symmetric
        and entry.domain_class is not None
        and entry.range_class is not None
        and classes_disjoint(entry.domain_class, entry.range_class, classes)
    ):
        yield "It is symmetric, but nothing is of the kinds at both its ends."


__all__ = ["VocabularyProblem", "check_vocabulary"]
