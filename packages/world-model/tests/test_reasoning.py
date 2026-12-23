"""Pure tests for reasoning: each axiom, limits, asserted-beats-derived."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from conftest import make_fact

from scf_world import (
    ClassDef,
    FactData,
    Layer,
    Mood,
    RelationDef,
    RelationKind,
    ValueType,
    WorldValidationError,
    derive,
)
from scf_world.ledger import LABEL_RELATION
from scf_world.rules import Rule, RuleDefinition, RuleRun, check, matches_of, run_rules

A = uuid.uuid4()
B = uuid.uuid4()
C = uuid.uuid4()
D = uuid.uuid4()


def _dt(year: int) -> datetime:
    return datetime(year, 1, 1, tzinfo=UTC)


def _rel(key: str, **flags: object) -> RelationDef:
    return RelationDef(key=key, label=key, kind=RelationKind.STATE, **flags)  # type: ignore[arg-type]


def _triples(derived: list) -> set[tuple[uuid.UUID, str, uuid.UUID | None, str | None]]:
    return {(d.subject_id, d.predicate_key, d.object_id, d.value) for d in derived}


def test_symmetric() -> None:
    fact = make_fact(subject=A, predicate="partner_of", object_id=B, value=None)
    derived, violations, capped = derive([fact], [_rel("partner_of", symmetric=True)])
    assert violations == [] and capped == []
    assert _triples(derived) == {(B, "partner_of", A, None)}
    assert derived[0].rule == "symmetric"
    assert derived[0].premise_ids == (fact.id,)


def test_inverse() -> None:
    fact = make_fact(subject=A, predicate="parent_of", object_id=B, value=None)
    relations = [
        _rel("parent_of", inverse_of="child_of"),
        _rel("child_of", inverse_of="parent_of"),
    ]
    derived, _, _ = derive([fact], relations)
    assert (B, "child_of", A, None) in _triples(derived)
    rules = {item.rule for item in derived}
    assert rules == {"inverse"}


def test_sub_property() -> None:
    fact = make_fact(subject=A, predicate="ceo_of", object_id=B, value=None)
    relations = [_rel("ceo_of", sub_property_of="works_at"), _rel("works_at")]
    derived, _, _ = derive([fact], relations)
    assert _triples(derived) == {(A, "works_at", B, None)}


def test_sub_property_applies_to_values() -> None:
    fact = make_fact(subject=A, predicate="hq_city", value="Berlin")
    relations = [_rel("hq_city", sub_property_of="located_in"), _rel("located_in")]
    derived, _, _ = derive([fact], relations)
    assert _triples(derived) == {(A, "located_in", None, "Berlin")}


def test_transitive_chain() -> None:
    ab = make_fact(subject=A, predicate="part_of", object_id=B, value=None)
    bc = make_fact(subject=B, predicate="part_of", object_id=C, value=None)
    cd = make_fact(subject=C, predicate="part_of", object_id=D, value=None)
    derived, _, _ = derive([ab, bc, cd], [_rel("part_of", transitive=True)])
    triples = _triples(derived)
    assert (A, "part_of", C, None) in triples
    assert (B, "part_of", D, None) in triples
    assert (A, "part_of", D, None) in triples  # through a derived premise
    deep = next(d for d in derived if d.subject_id == A and d.object_id == D)
    assert deep.depth == 2
    assert set(deep.premise_ids)  # proof carried


def test_validity_is_interval_intersection() -> None:
    ab = make_fact(
        subject=A,
        predicate="part_of",
        object_id=B,
        value=None,
        valid_from=_dt(2020),
        valid_to=_dt(2025),
        confidence=0.9,
    )
    bc = make_fact(
        subject=B,
        predicate="part_of",
        object_id=C,
        value=None,
        valid_from=_dt(2022),
        valid_to=None,
        confidence=0.7,
    )
    derived, _, _ = derive([ab, bc], [_rel("part_of", transitive=True)])
    assert len(derived) == 1
    assert derived[0].valid_from.instant == _dt(2022)
    assert derived[0].valid_to.instant == _dt(2025)
    assert derived[0].confidence == 0.7  # minimum of premises


def test_empty_intersection_means_no_derivation() -> None:
    ab = make_fact(
        subject=A,
        predicate="part_of",
        object_id=B,
        value=None,
        valid_from=_dt(2020),
        valid_to=_dt(2021),
    )
    bc = make_fact(
        subject=B,
        predicate="part_of",
        object_id=C,
        value=None,
        valid_from=_dt(2022),
        valid_to=None,
    )
    derived, _, _ = derive([ab, bc], [_rel("part_of", transitive=True)])
    assert derived == []


def test_asserted_identical_is_not_derived() -> None:
    ab = make_fact(subject=A, predicate="partner_of", object_id=B, value=None)
    ba = make_fact(subject=B, predicate="partner_of", object_id=A, value=None)
    derived, _, _ = derive([ab, ba], [_rel("partner_of", symmetric=True)])
    assert derived == []  # both directions already asserted


def test_derived_contradicting_asserted_functional_is_a_violation() -> None:
    # A reports to B; B is a supervisor; but A is asserted to report to C.
    asserted = make_fact(
        subject=A,
        predicate="reports_to",
        object_id=C,
        value=None,
        valid_from=_dt(2020),
    )
    premise = make_fact(
        subject=A,
        predicate="works_for",
        object_id=B,
        value=None,
        valid_from=_dt(2021),
    )
    relations = [
        _rel("reports_to", functional=True),
        _rel("works_for", sub_property_of="reports_to"),
    ]
    derived, violations, _ = derive([asserted, premise], relations)
    assert derived == []
    assert len(violations) == 1
    assert violations[0].asserted_fact_id == asserted.id
    assert violations[0].object_id == B


def test_depth_cap() -> None:
    chain = [uuid.uuid4() for _ in range(16)]
    facts = [
        make_fact(subject=chain[i], predicate="p", object_id=chain[i + 1], value=None)
        for i in range(len(chain) - 1)
    ]
    derived, _, _ = derive(facts, [_rel("p", transitive=True)], max_depth=3)
    assert derived
    assert max(item.depth for item in derived) == 3


def test_per_predicate_cap() -> None:
    ab = make_fact(subject=A, predicate="p", object_id=B, value=None)
    bc = make_fact(subject=B, predicate="p", object_id=C, value=None)
    cd = make_fact(subject=C, predicate="p", object_id=D, value=None)
    derived, _, capped = derive([ab, bc, cd], [_rel("p", transitive=True)], max_per_predicate=1)
    assert len(derived) == 1
    assert capped == ["p"]


def test_mood_and_untyped_facts_never_participate() -> None:
    planned = make_fact(subject=A, predicate="partner_of", object_id=B, value=None, mood=Mood.PLAN)
    open_fact = make_fact(
        subject=A,
        predicate=None,
        phrase="partners with",
        object_id=B,
        value=None,
        layer=Layer.OPEN,
    )
    derived, _, _ = derive([planned, open_fact], [_rel("partner_of", symmetric=True)])
    assert derived == []


def test_frontier_chain_derives_every_reachable_pair() -> None:
    # The frontier must still reach the same fixed point: every pair of
    # the chain, in chain order, is derived exactly once (minor 13).
    chain = [uuid.uuid4() for _ in range(7)]
    facts = [
        make_fact(subject=chain[i], predicate="p", object_id=chain[i + 1], value=None)
        for i in range(len(chain) - 1)
    ]
    derived, violations, capped = derive(facts, [_rel("p", transitive=True)])
    assert violations == [] and capped == []
    expected = {
        (chain[i], "p", chain[j], None) for i in range(len(chain)) for j in range(i + 2, len(chain))
    }
    assert _triples(derived) == expected
    assert len(derived) == len(expected)


def test_cycles_terminate() -> None:
    ab = make_fact(subject=A, predicate="p", object_id=B, value=None)
    ba = make_fact(subject=B, predicate="p", object_id=A, value=None)
    derived, _, _ = derive([ab, ba], [_rel("p", transitive=True, symmetric=True)])
    # Self-consequences from the cycle are entailed; the fixed point ends.
    assert all(item.depth <= 12 for item in derived)


def test_what_follows_is_known_from_the_day_its_last_premise_is() -> None:
    relation = [_rel("part_of", transitive=True)]

    def known(*premises: dict[str, datetime]) -> tuple[datetime | None, datetime | None]:
        first, second = premises
        facts = [
            make_fact(subject=A, predicate="part_of", object_id=B, value=None, **first),
            make_fact(subject=B, predicate="part_of", object_id=C, value=None, **second),
        ]
        [item], _, _ = derive(facts, relation)
        return item.valid_from.instant, item.known_on.instant

    assert known({"known_on": _dt(2020)}, {"known_on": _dt(2022)}) == (None, _dt(2022))
    assert known({"valid_from": _dt(2019)}, {"known_on": _dt(2022)}) == (None, _dt(2022))
    # Known true before the other began, so it follows from the day that one did.
    assert known({"valid_from": _dt(2024)}, {"known_on": _dt(2022)}) == (_dt(2024), None)


# --- people's own rules (#770) -------------------------------------------------- #

ACME, GLOBEX = uuid.UUID(int=1), uuid.UUID(int=2)
JUNE = datetime(2026, 6, 1, tzinfo=UTC)
CLASSES = {
    key: ClassDef(key=key, label=key, parent_keys=above)
    for key, above in (("firm", ()), ("supplier", ("firm",)))
}
RELATIONS = {
    row.key: row
    for row in (
        LABEL_RELATION,
        RelationDef("contract", "has contract", RelationKind.STATE, range_class="firm"),
        RelationDef(
            "owes",
            "owes",
            RelationKind.STATE,
            range_class="value",
            value_type=ValueType.AMOUNT,
            value_unit="EUR",
        ),
        RelationDef("ordered", "ordered", RelationKind.EVENT, value_type=ValueType.NUMBER),
        RelationDef("ends", "ends", RelationKind.STATE, value_type=ValueType.DATE),
        RelationDef("city", "city", RelationKind.STATE, functional=True),
    )
}


def _fact(relation: str, value: str | uuid.UUID, **more: Any) -> FactData:
    thing = value if isinstance(value, uuid.UUID) else None
    words = None if thing else str(value)
    fact = make_fact(
        subject=more.pop("subject", ACME), predicate=relation, object_id=thing, value=words, **more
    )
    return replace(fact, value_norm=RELATIONS[relation].read(words))


def _rule(key: str, *when: tuple[Any, ...], then: Any = "at risk", **more: Any) -> Rule:
    conditions = [dict(zip(("field", "op", "value"), item, strict=False)) for item in when]
    given = {"label": then} if isinstance(then, str) else then
    group = {"match": more.pop("match", "all"), "conditions": conditions}
    # As it is stored.
    definition = {"class": more.pop("kind", "firm"), "when": group, "then": given, **more}
    return Rule(key, RuleDefinition.model_validate(definition))


def _met(rule: Rule, *facts: FactData, at: datetime = JUNE) -> bool | None:
    check(rule, (), RELATIONS, CLASSES)
    result = matches_of(rule, facts, [ACME], RELATIONS, at=at)
    assert result.problem is None
    return None if result.unclear else bool(result.matches)


@pytest.mark.parametrize(
    ("when", "facts", "met"),
    [
        (("owes.sum", "gt", 10000), [("owes", "9,000.0 EUR"), ("owes", "€2k")], True),
        (("owes.sum", "gt", 10000), [("owes", "9,000.0 EUR")], False),
        (("owes.sum", "lt", 1), [], True),
        (("owes.sum", "gt", 1), [("owes", "5 EUR"), ("owes", "5 USD")], None),
        (("owes", "gt", 1), [("owes", "1,200 EUR")], None),
        (("owes", "gt", 1), [("owes", "1,200 EUR"), ("owes", "5 EUR")], True),
        (("owes.max", "gte", "2k EUR"), [("owes", "€2k"), ("owes", "€1k")], True),
        (("owes.min", "gte", "2k EUR"), [("owes", "€2k"), ("owes", "€1k")], False),
        (("contract", "is_null"), [], True),
        (("contract", "is_null"), [("contract", GLOBEX)], False),
        (("contract", "eq", str(GLOBEX)), [("contract", GLOBEX)], True),
        (("contract", "ne", str(GLOBEX)), [("contract", GLOBEX), ("contract", ACME)], False),
        (("contract.count", "eq", 2), [("contract", GLOBEX), ("contract", ACME)], True),
        (("ends", "lt", "2026-06-15"), [("ends", "14 June 2026")], True),
        (("ends", "lt", "2026-06-15"), [("ends", "03/04/2026")], None),
        (("city", "contains", "BER"), [("city", "Berlin")], True),
        (("city", "not_in", ["Paris", "Rome"]), [("city", "rome")], False),
    ],
)
def test_a_condition_compares_what_values_mean(
    when: tuple[Any, ...], facts: list[tuple[str, Any]], met: bool | None
) -> None:
    assert _met(_rule("r", when), *(_fact(*fact) for fact in facts)) is met


def test_conditions_join_with_all_any_and_none() -> None:
    owes, contract = _fact("owes", "€20k"), _fact("contract", GLOBEX)
    both = (("contract", "is_not_null"), ("owes.sum", "gt", 10000))
    for match, one, two in (("all", False, True), ("any", True, True), ("none", False, False)):
        rule = _rule("r", *both, match=match)
        assert (_met(rule, owes), _met(rule, owes, contract)) == (one, two)
    assert _met(_rule("r", *both, match="none"))


def test_a_match_gives_its_facts_and_a_plan_counts_only_when_the_rule_says_so() -> None:
    owes, plan = _fact("owes", "€8k"), _fact("owes", "€4k", mood=Mood.PLAN)
    when = ("owes.sum", "gt", 10000)
    assert _met(_rule("r", when), owes, plan) is False
    [match] = matches_of(
        _rule("r", when, include_plans=True), [owes, plan], [ACME], RELATIONS, at=JUNE
    ).matches
    assert {fact.id for fact in match.facts} == {owes.id, plan.id}


def test_an_event_counts_from_when_it_was() -> None:
    day = {
        "valid_from": datetime(2026, 5, 1, tzinfo=UTC),
        "valid_to": datetime(2026, 5, 2, tzinfo=UTC),
    }
    rule, ordered = _rule("r", ("ordered.sum", "gte", 5)), _fact("ordered", "5", **day)
    assert _met(rule, ordered)
    assert not _met(rule, ordered, at=datetime(2026, 4, 1, tzinfo=UTC))


@pytest.mark.parametrize(
    ("rule", "why"),
    [
        (_rule("r", ("__import__('os').system('id')", "eq", "x")), "unknown relation"),
        (_rule("r", ("owes; DROP TABLE world_fact", "eq", 1)), "unknown relation"),
        (_rule("r", ("owes.__class__", "eq", 1)), "unknown field"),
        (_rule("r", ("city.sum", "gt", 1)), "needs numbers"),
        (_rule("r", ("city", "gt", "x")), "does not work"),
        (_rule("r", ("city", "matches_glob", "*")), "does not work"),
        (_rule("r", ("owes.sum", "gt", "a lot")), "needs an amount"),
        (_rule("r", ("owes.count", "gt", "3")), "needs a number"),
        (_rule("r", ("owes", "in", 3)), "needs a list"),
        (_rule("r", ("contract", "eq", "Globex")), "a thing's id"),
        (_rule("r"), "at least one condition"),
        (_rule("r", ("city", "is_null"), kind="planet"), "unknown class"),
        (_rule("r", ("city", "is_null"), then={"relation": "contract", "value": "x"}), "a thing"),
        (_rule("r", ("city", "is_null"), then={"relation": "owes", "value": "lots"}), "is no"),
        (_rule("r", ("label", "ne", "At  risk")), "decide it itself"),
        (_rule("r", ("city", "is_null"), then={"relation": "city", "value": "x"}), "itself"),
    ],
)
def test_a_rule_that_cannot_work_is_refused_with_the_reason(rule: Rule, why: str) -> None:
    with pytest.raises(WorldValidationError, match=why):
        check(rule, (), RELATIONS, CLASSES)


def test_text_that_looks_like_code_is_only_text() -> None:
    code = "'; DROP TABLE world_fact; --"
    rule = _rule("r", ("city", "eq", code), then=code)
    assert _met(rule, _fact("city", code))
    [given] = _run([rule], _fact("city", code)).derived
    assert given.value == code


def test_rules_that_decide_each_other_are_refused_and_a_chain_runs_in_order() -> None:
    first = _rule("z_first", ("owes.sum", "gt", 1), then="owes")
    second = _rule("a_second", ("label", "eq", "Owes"), then="watch")
    check(second, [first], RELATIONS, CLASSES)
    assert [item.value for item in _run([second, first], _fact("owes", "5 EUR")).derived] == [
        "owes",
        "watch",
    ]
    back = _rule("z_first", ("label", "eq", "watch"), then="owes")
    with pytest.raises(WorldValidationError, match="through a_second"):
        check(back, [second], RELATIONS, CLASSES)


def _run(rules: list[Rule], *facts: FactData, things: int = 1, **more: Any) -> RuleRun:
    ids = [uuid.UUID(int=number) for number in range(1, things + 1)]
    of = {rule.key: ids for rule in rules}
    return run_rules(rules, facts, (), of, RELATIONS, CLASSES, now=JUNE, **more)


def test_what_a_rule_gives_holds_exactly_while_its_facts_do() -> None:
    def day(month: int) -> datetime:
        return datetime(2026, month, 1, tzinfo=UTC)

    facts = [
        _fact("owes", "€9k", valid_from=day(1)),
        _fact("owes", "€9k", valid_from=day(3), valid_to=day(8)),
        _fact("contract", GLOBEX, valid_from=day(5), valid_to=day(6)),
    ]
    rule = _rule("r", ("contract", "is_null"), ("owes.sum", "gt", 10000))
    given = _run([rule], *facts).derived
    assert [(i.valid_from.instant, i.valid_to.instant) for i in given] == [
        (day(3), day(5)),
        (day(6), day(8)),
    ]
    assert all(set(item.premise_ids) == {fact.id for fact in facts} for item in given)

    # Before the day a fact was first known true nobody knows, so nothing is said of it.
    known = replace(_fact("contract", GLOBEX, valid_to=day(6)), known_on=day(5))
    [after] = _run([_rule("r", ("contract", "is_null"))], known).derived
    assert after.valid_from.instant == day(6)


def test_a_rule_never_contradicts_what_is_stated() -> None:
    rule = _rule("r", ("owes", "is_not_null"), then={"relation": "city", "value": "Bonn"})
    owes = _fact("owes", "5 EUR")
    assert len(_run([rule], owes).derived) == 1
    assert _run([rule], owes, _fact("city", "Berlin")).derived == []


def test_a_rule_past_its_limits_gives_nothing_and_says_so_alone() -> None:
    rules = [_rule("r", ("city", "is_null")), _rule("s", ("nope", "is_null"), then="other")]
    many = _run(rules, things=10_001)
    assert (many.derived, sorted(many.problems)) == ([], ["r", "s"])
    assert "10,000 things" in many.problems["r"]

    ticks = iter(range(0, 1_000, 20))
    slow = _run(rules[:1], things=3, clock=lambda: float(next(ticks)))
    assert (slow.derived, "30 seconds" in slow.problems["r"]) == ([], True)

    one = _run([rules[1], rules[0]])
    assert ([item.value for item in one.derived], list(one.problems)) == (["at risk"], ["s"])


def test_a_rule_that_could_not_run_takes_along_those_it_feeds() -> None:
    """Without its label, "is not at risk" would be so of everything."""
    risk = _rule("risk", ("owes.sum", "gt", 1))
    safe = _rule("a_safe", ("label", "ne", "at risk"), then="safe")
    calm = _rule("calm", ("label", "eq", "safe"), then="calm")
    other = _rule("zz", ("city", "is_null"), then="homeless")
    rules, owes = [risk, safe, calm, other], _fact("owes", "5 EUR")

    def broken(run: RuleRun) -> dict[str, str]:
        assert [item.value for item in run.derived] == ["homeless"]
        return run.problems

    ticks = iter([0.0, 31.0, *[31.0] * 100])
    slow = broken(_run(rules, owes, clock=lambda: next(ticks)))
    assert "30 seconds" in slow["risk"]
    assert "'risk'" in slow["a_safe"] and "'a_safe'" in slow["calm"]

    back = _rule("risk", ("label", "eq", "round"))
    round_ = _rule("round", ("label", "eq", "at risk"), then="round")
    assert set(broken(_run([back, round_, safe, calm, other]))) == {
        "risk",
        "round",
        "a_safe",
        "calm",
    }
    unread = broken(_run(rules[1:], owes, unread={"risk": risk.definition.then}))
    assert set(unread) == {"a_safe", "calm"}
    everything = _run(rules[1:], owes, unread={"risk": None})
    assert (everything.derived, len(everything.problems)) == ([], 3), "it could give anything"


def test_many_events_give_one_fact_with_a_bounded_reason() -> None:
    first = datetime(2024, 1, 1, tzinfo=UTC)
    orders = [
        _fact("ordered", "10", valid_from=first + timedelta(days=n), valid_to=None)
        for n in range(800)
    ]
    rule = _rule("r", ("ordered.sum", "gt", 100))
    [given] = _run([rule], *orders).derived
    assert given.valid_from.instant == first + timedelta(days=10)
    assert given.valid_to.instant is None
    assert len(given.premise_ids) == 100
    # One more changes neither the fact nor its reason.
    [again] = _run([rule], *orders, _fact("ordered", "10", valid_from=JUNE)).derived
    assert (again.id, set(again.premise_ids)) == (given.id, set(given.premise_ids))

    ticks = iter(range(1_000))
    slow = _run([rule], *orders, clock=lambda: float(next(ticks)))
    assert (slow.derived, "30 seconds" in slow.problems["r"]) == ([], True)


def test_the_fact_that_starts_a_span_is_always_a_reason() -> None:
    first = datetime(2024, 1, 1, tzinfo=UTC)
    orders = [_fact("ordered", "10", valid_from=first + timedelta(days=n)) for n in range(150)]
    [given] = _run([_rule("r", ("ordered.count", "gte", 130))], *orders).derived
    assert given.valid_from.instant == orders[129].valid_from
    assert orders[129].id in given.premise_ids
    assert len(given.premise_ids) == 100


def test_the_facts_that_end_a_span_are_reasons_too() -> None:
    first = datetime(2024, 1, 1, tzinfo=UTC)
    days = [first + timedelta(days=n) for n in range(200)]
    orders = [_fact("ordered", "10", valid_from=day) for day in days[:150]]
    contract = _fact("contract", GLOBEX, valid_from=days[160], valid_to=days[170])
    rule = _rule("r", ("ordered.count", "gte", 130), ("contract", "is_null"))
    before, after = sorted(
        _run([rule], *orders, contract).derived, key=lambda item: item.valid_from.instant or first
    )
    assert (before.valid_to.instant, after.valid_from.instant) == (days[160], days[170])
    assert {orders[129].id, contract.id} <= set(before.premise_ids)
    assert contract.id in after.premise_ids
    assert len(before.premise_ids) == len(after.premise_ids) == 100


def test_a_rule_gives_only_so_many_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("scf_world.rules.MAX_GIVEN", 2)
    rule = _rule("r", ("city", "is_null"))
    assert len(_run([rule], things=2).derived) == 2
    many = _run([rule], things=3)
    assert (many.derived, many.problems) == ([], {"r": "it gives more than 2 facts"})


def test_events_are_counted_one_by_one() -> None:
    orders = [
        _fact("ordered", "10", valid_from=datetime(2026, month, 1, tzinfo=UTC))
        for month in (1, 2, 3)
    ]
    assert _met(_rule("r", ("ordered.count", "eq", 3)), *orders)
    assert _met(_rule("r", ("owes.count", "eq", 1)), _fact("owes", "€5"), _fact("owes", "5 EUR"))


@pytest.mark.parametrize(
    ("match", "city", "met"),
    [
        ("any", "Berlin", True),
        ("any", "Rome", None),
        ("all", "Berlin", None),
        ("all", "Rome", False),
        ("none", "Berlin", False),
        ("none", "Rome", None),
    ],
)
def test_what_nobody_can_tell_matters_only_when_the_rest_does_not_settle_it(
    match: str, city: str, met: bool | None
) -> None:
    rule = _rule("r", ("city", "eq", "Berlin"), ("owes", "gt", 1), match=match)
    unread = _fact("owes", "1,200 EUR")
    assert _met(rule, _fact("city", city), unread) is met


@pytest.mark.parametrize(
    ("said", "op", "asked", "met"),
    [
        ("2026", "lt", "2026-05-03", None),
        ("2026", "eq", "2026-05-03", None),
        ("2026", "ne", "2026-05-03", None),
        ("2026", "gte", "2026-01-01", True),
        ("2026", "gt", "2026-01-01", None),
        ("May 2026", "lt", "2026-06-01", True),
        ("May 2026", "in", ["2026-05-03", "2025"], None),
        ("May 2026", "in", ["2026-05-03", "2026"], True),
        ("2026-05-03", "eq", "2026", True),
        ("2026-05-03", "gt", "2026", False),
        ("2026-05-03", "gt", "2025", True),
        ("2026", "eq", "2027", False),
    ],
)
def test_a_year_is_not_its_first_day(said: str, op: str, asked: Any, met: bool | None) -> None:
    assert _met(_rule("r", ("ends", op, asked)), _fact("ends", said)) is met
    if op != "in":
        assert _met(_rule("r", ("ends.min", op, asked)), _fact("ends", said)) is met


@pytest.mark.parametrize("number", [int("9" * 200), 1e300])
@pytest.mark.parametrize("field", ["owes.sum", "ordered.sum"])
def test_a_number_that_is_too_large_is_refused(field: str, number: float) -> None:
    with pytest.raises(WorldValidationError, match="too large"):
        check(_rule("r", (field, "gt", number)), (), RELATIONS, CLASSES)
