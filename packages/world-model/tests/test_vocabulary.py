"""Changing the vocabulary, and checking it as a whole (#754)."""

from __future__ import annotations

import tracemalloc
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import T0, WS, FakeClock
from sqlalchemy import select

from scf_db.models.world import WorldCheck
from scf_world import (
    AssertResult,
    ClassDef,
    ConflictError,
    InvalidatedReason,
    Layer,
    NotFoundError,
    RelationDef,
    RelationKind,
    SourceKind,
    StatementInput,
    WorldModelService,
    WorldValidationError,
    types_compatible,
)
from scf_world.vocabulary import _loops, check_vocabulary


def _say(service: WorldModelService, subject: str, relation: str, **rest: Any) -> AssertResult:
    return service.assert_input(
        WS,
        StatementInput(phrase=relation, subject_name=subject, predicate_key=relation, **rest),
        source_kind=SourceKind.PERSON,
        actor="u1",
    )


def _relation(service: WorldModelService, key: str, **rest: Any) -> RelationDef:
    return service.create_relation(WS, key=key, label=key, kind=RelationKind.STATE, **rest)


def _ends(
    service: WorldModelService, key: str, as_of: datetime = T0
) -> dict[str | None, datetime | None]:
    facts = service.repository.group_facts(WS, as_of=as_of, predicate_key=key)
    return {fact.value: fact.valid_to for fact in facts}


# --- several parents ------------------------------------------------------------ #


def test_a_kind_can_have_several_parents_and_no_loop(service: WorldModelService) -> None:
    for key in ("employer", "customer"):
        service.create_class(WS, key=key, label=key)
    shop = service.create_class(WS, key="shop", label="Shop", parent_keys=["employer", "customer"])
    assert shop.parent_keys == ("employer", "customer")
    classes = {entry.key: entry for entry in service.list_classes(WS)}
    assert types_compatible("shop", "employer", classes)
    assert types_compatible("shop", "customer", classes)
    assert not types_compatible("employer", "customer", classes)

    service.create_class(WS, key="kiosk", label="Kiosk", parent_keys=["shop"])
    with pytest.raises(WorldValidationError, match="a loop"):
        service.update_class(WS, ClassDef(key="customer", label="c", parent_keys=("kiosk",)))


def test_a_relation_is_never_above_itself(service: WorldModelService) -> None:
    knows = _relation(service, "knows")
    _relation(service, "likes", sub_property_of="knows")
    for general in ("likes", "knows"):
        with pytest.raises(WorldValidationError, match="a loop"):
            service.update_relation(WS, replace(knows, sub_property_of=general))


# --- change --------------------------------------------------------------------- #


def test_a_change_gives_the_entry_before_and_after(service: WorldModelService) -> None:
    service.create_class(WS, key="org", label="Org")
    change = service.update_class(WS, ClassDef(key="org", label="Organisation"))
    assert (change.old.label, change.new.label) == ("Org", "Organisation")
    assert [entry.label for entry in service.list_classes(WS)] == ["Organisation"]
    with pytest.raises(NotFoundError):
        service.update_class(WS, ClassDef(key="nope", label="x"))
    with pytest.raises(WorldValidationError, match="unknown parent"):
        service.update_class(WS, ClassDef(key="org", label="x", parent_keys=("nope",)))
    with pytest.raises(NotFoundError):
        service.update_relation(WS, RelationDef(key="nope", label="x", kind=RelationKind.STATE))
    with pytest.raises(WorldValidationError, match="SCF uses this relation itself"):
        service.delete_relation(WS, "known_as")


def test_facts_end_by_a_relations_rules_as_they_now_are(service: WorldModelService) -> None:
    relation = _relation(service, "led_by", range_class="value")
    _say(service, "Acme", "led_by", value="Ada", valid_from_text="2020")
    _say(service, "Acme", "led_by", value="Ben", valid_from_text="2023")
    assert _ends(service, "led_by") == {"Ada": None, "Ben": None}

    service.update_relation(WS, replace(relation, functional=True))
    assert _ends(service, "led_by") == {"Ada": datetime(2023, 1, 1, tzinfo=UTC), "Ben": None}

    service.update_relation(WS, relation)
    assert _ends(service, "led_by") == {"Ada": None, "Ben": None}


# --- remove --------------------------------------------------------------------- #


def test_a_kind_in_use_goes_only_when_another_takes_its_place(service: WorldModelService) -> None:
    for key in ("firm", "org"):
        service.create_class(WS, key=key, label=key)
    service.create_class(WS, key="bank", label="Bank", parent_keys=["firm", "org"])
    _relation(service, "works_for", range_class="firm")
    _say(service, "Ada", "works_for", object_name="Acme", object_type="firm")

    with pytest.raises(ConflictError) as refused:
        service.delete_class(WS, "firm")
    # Acme's name is a fact too.
    assert "2 facts about 1 things, and named by bank, works_for" in str(refused.value)
    with pytest.raises(WorldValidationError, match="replacement"):
        service.delete_class(WS, "firm", replace_with="firm")

    removal = service.delete_class(WS, "firm", replace_with="org")
    assert (removal.moved, removal.replaced_by) == (1, "org")
    assert {change.new.key for change in removal.changes} == {"bank", "works_for"}
    classes = {entry.key: entry for entry in service.list_classes(WS)}
    assert classes.keys() == {"org", "bank"}
    assert classes["bank"].parent_keys == ("org",)
    relation = service.get_relation(WS, "works_for")
    assert relation is not None
    assert relation.range_class == "org"
    types = {entity.label: entity.type_key for entity in service.repository.list_entities(WS)}
    assert types == {"Ada": None, "Acme": "org"}


def test_a_kind_is_not_replaced_when_that_makes_a_loop(service: WorldModelService) -> None:
    service.create_class(WS, key="top", label="top")
    service.create_class(WS, key="middle", label="middle", parent_keys=["top"])
    service.create_class(WS, key="low", label="low", parent_keys=["middle"])
    with pytest.raises(WorldValidationError, match="a loop"):
        service.delete_class(WS, "top", replace_with="low")


def test_entries_nothing_uses_simply_go(service: WorldModelService) -> None:
    service.create_class(WS, key="org", label="Org")
    _relation(service, "sells")
    assert service.delete_class(WS, "org").old.key == "org"
    assert service.delete_relation(WS, "sells").old.key == "sells"
    assert service.list_classes(WS) == []
    assert [relation.key for relation in service.list_relations(WS)] == ["known_as", "label"]
    with pytest.raises(NotFoundError):
        service.delete_class(WS, "org")


def test_a_relation_in_use_goes_only_when_another_takes_its_place(
    service: WorldModelService, clock: FakeClock
) -> None:
    _relation(service, "run_by", range_class="value")
    _relation(service, "led_by", range_class="value", functional=True)
    _relation(service, "owned_by", sub_property_of="run_by", range_class="value")
    ada = _say(service, "Acme", "run_by", value="Ada", valid_from_text="2020").fact
    _say(service, "Acme", "led_by", value="Ben", valid_from_text="2023")
    _say(service, "Acme", "owned_by", value="Cy")
    service.derive(WS, actor="u1")  # so Cy runs Acme too

    with pytest.raises(ConflictError) as refused:
        service.delete_relation(WS, "run_by")
    assert "2 facts, and named by owned_by" in str(refused.value)
    with pytest.raises(WorldValidationError, match="unknown replacement"):
        service.delete_relation(WS, "run_by", replace_with="known_as")
    service.create_relation(WS, key="hired", label="hired", kind=RelationKind.EVENT)
    with pytest.raises(WorldValidationError, match="another state"):
        service.delete_relation(WS, "run_by", replace_with="hired")

    clock.tick(days=1)
    service.delete_relation(WS, "run_by", replace_with="led_by")

    # A correction: the earlier record is kept, and the new relation's rules end the fact.
    assert service.get_fact(WS, ada.id).invalidated_reason is InvalidatedReason.SUPERSEDED
    assert _ends(service, "led_by", clock.now) == {
        "Ada": datetime(2023, 1, 1, tzinfo=UTC),
        "Ben": None,
    }
    assert service.repository.group_facts(WS, as_of=clock.now, layer=Layer.DERIVED) == []
    owned = service.get_relation(WS, "owned_by")
    assert owned is not None
    assert owned.sub_property_of == "led_by"


def test_a_replaced_relations_facts_keep_their_quotes(service: WorldModelService) -> None:
    _relation(service, "run_by", range_class="value")
    _relation(service, "led_by", range_class="value")
    ada = _say(service, "Acme", "run_by", value="Ada").fact
    service.repository.insert_evidence(
        WS,
        fact_id=ada.id,
        source_ref="doc:1",
        chunk_index=0,
        quote="Ada runs Acme",
        start_offset=0,
        end_offset=13,
        doc_time=None,
        now=T0,
    )
    service.delete_relation(WS, "run_by", replace_with="led_by")
    [fact] = service.query_facts(WS, predicate="led_by")
    assert fact.supersedes_id == ada.id
    [quote] = service.repository.evidence_for(WS, [fact.id])[fact.id]
    assert quote.quote == "Ada runs Acme"


def test_a_replaced_relations_facts_keep_a_persons_word(service: WorldModelService) -> None:
    _relation(service, "run_by", range_class="value")
    _relation(service, "led_by", range_class="value")
    both = [_say(service, "Acme", key, value="Ada").fact for key in ("run_by", "led_by")]
    alone = _say(service, "Acme", "run_by", value="Ben").fact
    for fact, person in zip((*both, alone), ("u1", "u2", "u3"), strict=True):
        service.confirm(WS, fact.id, actor=person)
    service.delete_relation(WS, "run_by", replace_with="led_by")

    facts = {fact.value: fact.id for fact in service.query_facts(WS, predicate="led_by")}
    assert facts["Ada"] == both[1].id, "two that say the same became one"
    checks = service.session.execute(select(WorldCheck.key, WorldCheck.decided_by)).tuples()
    word = dict(checks.all())
    assert (word[str(facts["Ada"])], word[str(facts["Ben"])]) == ("u2", "u3")


# --- check ---------------------------------------------------------------------- #


def _kind(key: str, *parents: str, disjoint: tuple[str, ...] = ()) -> ClassDef:
    return ClassDef(key=key, label=key, parent_keys=parents, disjoint_with=disjoint)


def _rel(key: str, **rest: Any) -> RelationDef:
    return RelationDef(key=key, label=key, kind=RelationKind.STATE, **rest)


def _found(problem: str, *entries: ClassDef | RelationDef) -> list[str]:
    """The keys with that problem and no other, when everything is in use."""
    classes = {e.key: e for e in entries if isinstance(e, ClassDef)}
    relations = {e.key: e for e in entries if isinstance(e, RelationDef)}
    items = check_vocabulary(classes, relations, used_classes=classes, used_relations=relations)
    assert {item.problem for item in items} <= {problem}
    return [item.key for item in items]


def test_loops_in_a_long_chain_are_found_without_every_pair() -> None:
    tracemalloc.start()
    chain = {f"k{n}": (f"k{n + 1}",) for n in range(5000)}
    assert list(_loops(chain)) == []
    [loop] = _loops({**chain, "k4999": ("k0",)})
    assert len(loop) == 5000
    assert list(_loops({"a": ("b", "a"), "b": ("c",), "c": ("b", "gone")})) == [("a",), ("b", "c")]
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak < 20_000_000


def test_check_finds_loops() -> None:
    kinds = (_kind("a", "b"), _kind("b", "c"), _kind("c", "a"), _kind("d", "a"))
    assert _found("loop", *kinds) == ["a"]
    assert _found("loop", _rel("x", sub_property_of="y"), _rel("y", sub_property_of="x")) == ["x"]


def test_check_finds_entries_that_do_not_exist() -> None:
    assert _found(
        "missing",
        _kind("a", "gone"),
        _rel("x", domain_class="a", range_class="gone"),
        _rel("y", inverse_of="gone"),
        _rel("z", range_class="value"),
    ) == ["a", "x", "y"]


def test_check_finds_inverses_that_do_not_match() -> None:
    assert _found(
        "inverse",
        _rel("above", inverse_of="below"),
        _rel("below", inverse_of="above"),
        _rel("owns", inverse_of="owned_by"),
        _rel("owned_by"),
        _rel("has", inverse_of="above"),
    ) == ["owns", "has"]


@pytest.mark.parametrize(
    "entries",
    [
        (_kind("a", "a1", "a2"), _kind("a1"), _kind("a2", disjoint=("a1",))),
        (_kind("a", "b"), _kind("b", disjoint=("a",))),
        (_rel("a", range_class="value", transitive=True),),
        (_rel("a", transitive=True, functional=True),),
        (
            _rel("a", range_class="value", sub_property_of="b"),
            _rel("b", range_class="k"),
            _kind("k"),
        ),
        (
            _rel("a", symmetric=True, domain_class="k", range_class="j"),
            _kind("k", disjoint=("j",)),
            _kind("j"),
        ),
    ],
)
def test_check_finds_rules_that_contradict_each_other(
    entries: tuple[ClassDef | RelationDef, ...],
) -> None:
    assert _found("contradiction", *entries) == ["a"]


def test_check_finds_entries_nothing_uses(service: WorldModelService) -> None:
    for key, parents in (("top", []), ("firm", ["top"]), ("ghost", [])):
        service.create_class(WS, key=key, label=key, parent_keys=parents)
    _relation(service, "works_for", range_class="firm")
    _relation(service, "haunts")
    _say(service, "Ada", "works_for", object_name="Acme", object_type="firm")
    items = service.check_vocabulary(WS)
    assert [(item.problem, item.entry, item.key) for item in items] == [
        ("unused", "class", "ghost"),
        ("unused", "relation", "haunts"),
    ]
