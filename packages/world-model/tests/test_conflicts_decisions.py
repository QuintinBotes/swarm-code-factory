"""Pure tests for functional conflicts and decision drift."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from conftest import make_fact

from scf_world import (
    ClassDef,
    FactData,
    InvalidatedReason,
    Mood,
    RelationDef,
    RelationKind,
    drift,
    functional_conflicts,
)
from scf_world.conflicts import structural_conflicts

A = uuid.uuid4()
B = uuid.uuid4()
C = uuid.uuid4()

BASED_IN = RelationDef(
    key="based_in",
    label="based in",
    kind=RelationKind.STATE,
    range_class="value",
    functional=True,
)
HAS_CEO = RelationDef(
    key="has_ceo", label="has CEO", kind=RelationKind.STATE, inverse_functional=True
)


def _dt(year: int) -> datetime:
    return datetime(year, 1, 1, tzinfo=UTC)


def test_overlapping_functional_values_conflict() -> None:
    berlin = make_fact(subject=A, value="Berlin", valid_from=_dt(2020), valid_to=_dt(2025))
    munich = make_fact(subject=A, value="Munich", valid_from=_dt(2023), valid_to=None)
    conflicts = functional_conflicts([berlin, munich], [BASED_IN])
    assert len(conflicts) == 1
    assert conflicts[0].kind == "functional_overlap"
    assert set(conflicts[0].fact_ids) == {berlin.id, munich.id}


def test_clean_succession_is_not_a_conflict() -> None:
    berlin = make_fact(subject=A, value="Berlin", valid_from=_dt(2020), valid_to=_dt(2023))
    munich = make_fact(subject=A, value="Munich", valid_from=_dt(2023), valid_to=None)
    assert functional_conflicts([berlin, munich], [BASED_IN]) == []


def test_same_value_overlap_is_not_a_conflict() -> None:
    one = make_fact(subject=A, value="Berlin", valid_from=_dt(2020), valid_to=_dt(2025))
    two = make_fact(subject=A, value="Berlin", valid_from=_dt(2022), valid_to=None)
    assert functional_conflicts([one, two], [BASED_IN]) == []


def test_unknown_start_pairs_are_left_to_temporal() -> None:
    berlin = make_fact(subject=A, value="Berlin", valid_from=None)
    munich = make_fact(subject=A, value="Munich", valid_from=_dt(2023))
    assert functional_conflicts([berlin, munich], [BASED_IN]) == []


def test_inverse_functional_overlap() -> None:
    one = make_fact(
        subject=A,
        predicate="has_ceo",
        phrase="has CEO",
        object_id=C,
        value=None,
        valid_from=_dt(2020),
    )
    two = make_fact(
        subject=B,
        predicate="has_ceo",
        phrase="has CEO",
        object_id=C,
        value=None,
        valid_from=_dt(2021),
    )
    conflicts = functional_conflicts([one, two], [HAS_CEO])
    assert len(conflicts) == 1
    assert conflicts[0].kind == "inverse_functional_overlap"
    assert conflicts[0].object_id == C


def test_unknown_start_eternal_pair_is_a_conflict() -> None:
    # Temporal closing only runs for STATE relations, so an eternal
    # functional pair with unknown starts must surface here (M10).
    born_in = RelationDef(
        key="born_in",
        label="born in",
        kind=RelationKind.ETERNAL,
        range_class="value",
        functional=True,
    )
    uk = make_fact(subject=A, predicate="born_in", phrase="born in", value="UK", valid_from=None)
    fr = make_fact(
        subject=A, predicate="born_in", phrase="born in", value="France", valid_from=None
    )
    conflicts = functional_conflicts([uk, fr], [born_in])
    assert len(conflicts) == 1
    assert conflicts[0].kind == "functional_overlap"


def test_unknown_start_event_pair_is_a_conflict() -> None:
    founded = RelationDef(
        key="founded_in",
        label="founded in",
        kind=RelationKind.EVENT,
        range_class="value",
        functional=True,
    )
    one = make_fact(
        subject=A, predicate="founded_in", phrase="founded in", value="UK", valid_from=None
    )
    two = make_fact(
        subject=A, predicate="founded_in", phrase="founded in", value="France", valid_from=None
    )
    conflicts = functional_conflicts([one, two], [founded])
    assert len(conflicts) == 1
    assert conflicts[0].kind == "functional_overlap"


def test_non_functional_relations_do_not_conflict() -> None:
    plain = RelationDef(key="based_in", label="based in", kind=RelationKind.STATE)
    berlin = make_fact(subject=A, value="Berlin", valid_from=_dt(2020))
    munich = make_fact(subject=A, value="Munich", valid_from=_dt(2021))
    assert functional_conflicts([berlin, munich], [plain]) == []


def test_drift_statuses() -> None:
    live = make_fact(subject=A, value="Berlin")
    retracted = make_fact(
        subject=A,
        value="Munich",
        invalidated_at=_dt(2026),
        invalidated_reason=InvalidatedReason.RETRACTED,
    )
    old = make_fact(
        subject=A,
        value="Hamburg",
        invalidated_at=_dt(2026),
        invalidated_reason=InvalidatedReason.SUPERSEDED,
    )
    successor_id = uuid.uuid4()
    report = drift([live, retracted, old], {old.id: successor_id})
    assert report.drifted is True
    by_id = {item.fact_id: item for item in report.items}
    assert by_id[live.id].status == "unchanged"
    assert by_id[retracted.id].status == "invalidated"
    assert by_id[retracted.id].reason == "retracted"
    assert by_id[old.id].status == "superseded"
    assert by_id[old.id].superseded_by == successor_id


def test_drift_clean_when_all_live() -> None:
    report = drift([make_fact(subject=A), make_fact(subject=B)])
    assert report.drifted is False
    assert all(item.status == "unchanged" for item in report.items)


# --- what the vocabulary rules out (#768) --------------------------------------- #

CLASSES = {
    "agent": ClassDef(key="agent", label="Agent"),
    "person": ClassDef(key="person", label="Person", parent_keys=("agent",)),
    "place": ClassDef(key="place", label="Place", disjoint_with=("person",)),
}
MANAGES = RelationDef(
    key="manages",
    label="manages",
    kind=RelationKind.STATE,
    domain_class="agent",
    range_class="agent",
    asymmetric=True,
    irreflexive=True,
)


def _manages(subject: uuid.UUID, target: uuid.UUID, **more: Any) -> FactData:
    return make_fact(
        subject=subject,
        predicate="manages",
        phrase="manages",
        object_id=target,
        value=None,
        **more,
    )


def _ruled_out(
    *facts: FactData,
    kinds: dict[uuid.UUID, str] | None = None,
    said: dict[uuid.UUID, str] | None = None,
) -> list[tuple[str, set[uuid.UUID]]]:
    found = structural_conflicts(
        facts, {"manages": MANAGES}, CLASSES, kinds=kinds or {}, said=said or {}
    )
    return [(conflict.kind, set(conflict.fact_ids)) for conflict in found]


def _both_ways(**more: Any) -> list[FactData]:
    return [_manages(A, B), _manages(B, A, **more)]


def test_a_relation_both_ways_where_one_is_allowed() -> None:
    one, other = _both_ways()
    assert _ruled_out(one, other) == [("both_ways", {one.id, other.id})]
    # One after the other is fine.
    first = _manages(A, B, valid_from=_dt(2020), valid_to=_dt(2022))
    then = _manages(B, A, valid_from=_dt(2022))
    assert _ruled_out(first, then) == []


def test_a_thing_related_to_itself_where_it_cannot_be() -> None:
    fact = _manages(A, A)
    assert _ruled_out(fact) == [("self", {fact.id})]


def test_the_wrong_kind_of_thing_for_its_relation() -> None:
    fact = _manages(A, B)
    assert _ruled_out(fact, kinds={A: "person", B: "place"}) == [("wrong_kind", {fact.id})]
    assert _ruled_out(fact, kinds={A: "person"}) == []  # a person is an agent; B has no kind


def test_two_kinds_that_exclude_each_other() -> None:
    person, place = (
        make_fact(subject=A, predicate=None, phrase="is a", value=v) for v in ("person", "place")
    )
    said = {person.id: "person", place.id: "place"}
    assert _ruled_out(person, place, said=said) == [("exclusive_kinds", {person.id, place.id})]
    # What a document says against the kind the thing has.
    assert _ruled_out(place, kinds={A: "person"}, said=said) == [("exclusive_kinds", {place.id})]
    assert _ruled_out(person, kinds={A: "agent"}, said=said) == []


def test_a_plan_never_contradicts() -> None:
    plan = {"mood": Mood.PLAN}
    place = make_fact(subject=A, predicate=None, phrase="is a", value="place", **plan)
    assert _ruled_out(*_both_ways(**plan)) == []
    assert _ruled_out(_manages(A, A, **plan)) == []
    assert _ruled_out(_manages(A, B, **plan), kinds={B: "place"}) == []
    assert _ruled_out(place, kinds={A: "person"}, said={place.id: "place"}) == []


def test_a_contradiction_keeps_its_key_until_its_facts_change() -> None:
    one, other = _both_ways()

    def key(*facts: FactData) -> str:
        [found] = structural_conflicts(facts, {"manages": MANAGES}, CLASSES, kinds={}, said={})
        return found.key

    assert key(one, other) == key(other, one)
    assert key(one, _manages(B, A)) != key(one, other)
