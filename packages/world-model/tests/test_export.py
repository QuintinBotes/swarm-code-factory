"""The export (#776), read back with a standard RDF library, on both databases."""

from __future__ import annotations

import json
import tracemalloc
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from conftest import T0, WS, WS2, FakeClock
from rdflib import Graph, Literal, URIRef
from rdflib.compare import isomorphic
from rdflib.namespace import OWL, PROV, RDF, RDFS, XSD
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

import scf_world.export as export
from scf_db.models import Workspace
from scf_world import (
    ClassDef,
    Mood,
    RelationDef,
    RelationKind,
    SourceKind,
    StatementInput,
    WorldModelService,
    WorldRepository,
)
from scf_world.export import Counts, ExportFormat, export_facts, export_vocabulary
from scf_world.ledger import ALSO_ENTERED
from scf_world.linking import refresh_links
from scf_world.removal import plan_removal, remove_fact

BASE = f"urn:scf:{WS}:"
PERSON: dict[str, Any] = {"source_kind": SourceKind.PERSON, "actor": "user:a"}
#: Text that breaks a writer that doesn't escape.
HARD = 'She said "no" \\ then\nleft\r\t— 他领导这个项目 <b> . ; @prefix'


def scf(name: str) -> URIRef:
    return URIRef(f"urn:scf:vocab:{name}")


def say(service: WorldModelService, phrase: str, value: str, **more: Any) -> uuid.UUID:
    key = more.pop("key", None)
    said = StatementInput(
        subject_name=more.pop("subject", "Apollo"),
        phrase=phrase,
        predicate_key=key,
        **({"value": value} if not more.pop("thing", False) else {"object_name": value}),
        **more,
    )
    return service.assert_input(WS, said, **PERSON).fact.id


def exported(
    service: WorldModelService,
    format: ExportFormat = ExportFormat.TURTLE,
    *,
    at: datetime | None = None,
    as_of: datetime | None = None,
    workspace_id: uuid.UUID = WS,
) -> tuple[Graph, Counts, str]:
    counts, now = Counts(), service._now()
    file = "".join(
        export_facts(
            service, workspace_id, format=format, counts=counts, at=at or now, as_of=as_of or now
        )
    )
    return read(file, format), counts, file


def read(file: str, format: ExportFormat) -> Graph:
    return Graph().parse(data=file, format={"turtle": "turtle", "jsonld": "json-ld"}[format])


def node(fact_id: uuid.UUID) -> URIRef:
    return URIRef(f"{BASE}fact:{fact_id}")


def plain(graph: Graph, name: str) -> set[str]:
    """What the plain triples say of a relation or phrase."""
    return {
        str(o)
        for kind in ("relation", "phrase")
        for o in graph.objects(None, URIRef(f"{BASE}{kind}:{name}"))
    }


@pytest.fixture
def world(service: WorldModelService, clock: FakeClock) -> WorldModelService:
    service.create_relation(
        WS, key="led_by", label="led by", kind=RelationKind.STATE, functional=True
    )
    clock.tick(days=1)
    return service


@pytest.mark.parametrize("format", list(ExportFormat))
def test_a_fact_has_its_dates_confidence_source_and_quote(world, clock, format) -> None:
    fact_id = say(world, "is hosted in", HARD, valid_from_text="2025-03", confidence=0.75)
    world.repository.insert_evidence(
        WS,
        fact_id=fact_id,
        source_ref="notes/apollo.md",
        chunk_index=0,
        quote=HARD,
        start_offset=0,
        end_offset=len(HARD),
        doc_time=T0,
        now=clock.now,
    )

    graph, counts, _ = exported(world, format)

    fact = node(fact_id)
    assert str(graph.value(fact, RDF.object)) == HARD
    assert graph.value(fact, scf("phrase")) == Literal("is hosted in")
    assert graph.value(fact, scf("confidence")).toPython() == 0.75
    assert graph.value(fact, scf("validFrom")).toPython() == datetime(2025, 3, 1, tzinfo=UTC)
    assert str(graph.value(fact, scf("validFromPrecision"))) == "month"
    assert graph.value(fact, scf("validUntil")) is None
    assert graph.value(fact, PROV.generatedAtTime).toPython() == clock.now
    assert str(graph.value(fact, scf("recordedBy"))) == "user:a"
    quote = graph.value(fact, PROV.hadPrimarySource)
    assert str(graph.value(quote, PROV.value)) == HARD
    assert str(graph.value(quote, scf("source"))) == "notes/apollo.md"
    assert graph.value(quote, scf("documentTime")).toPython() == T0
    subject = graph.value(fact, RDF.subject)
    assert str(graph.value(subject, RDFS.label)) == "Apollo"
    assert plain(graph, "is%20hosted%20in") == {HARD}
    assert len(set(graph.subjects(RDF.type, RDF.Statement))) == counts.facts
    assert len(set(graph.subjects(RDF.type, scf("Thing")))) == counts.things == 1


def test_only_what_is_simply_so_is_a_plain_triple(world, clock) -> None:
    say(world, "is hosted in", "Berlin")
    plan = say(world, "is planned for", "2027", mood=Mood.PLAN)
    sides = [say(world, "led by", name, key="led_by") for name in ("Ana", "Bo")]
    gone = say(world, "was cancelled", "yes")
    ended = say(world, "ran in", "Paris", valid_to_text="2020")
    world.create_relation(
        WS, key="part_of", label="part of", kind=RelationKind.ETERNAL, transitive=True
    )
    say(world, "part of", "Space", key="part_of", thing=True)
    say(world, "part of", "Research", key="part_of", thing=True, subject="Space")
    clock.tick(days=1)
    world.retract(WS, gone, actor="user:a")
    world.derive(WS, actor="rules")

    graph, _, _ = exported(world)

    def state(fact_id: uuid.UUID) -> str:
        return str(graph.value(node(fact_id), scf("state")))

    assert plain(graph, "is%20hosted%20in") == {"Berlin"}
    assert (state(plan), plain(graph, "is%20planned%20for")) == ("plan", set())
    assert [graph.value(node(s), scf("disputed")).toPython() for s in sides] == [True, True]
    assert plain(graph, "led_by") == set()
    assert (state(gone), plain(graph, "was%20cancelled")) == ("withdrawn", set())
    assert str(graph.value(node(gone), scf("withdrawnBecause"))) == "retracted"
    assert graph.value(node(gone), PROV.invalidatedAtTime).toPython() == clock.now
    assert (state(ended), plain(graph, "ran%20in")) == ("ended", set())
    (worked_out,) = graph.subjects(scf("workedOut"), Literal(True))
    assert str(graph.value(worked_out, scf("rule"))) == "transitive"
    premises = set(graph.objects(worked_out, PROV.wasDerivedFrom))
    assert len(premises) == 2
    # Two facts were stated; the third, worked out from them, is no plain triple.
    assert len(plain(graph, "part_of")) == 2


def test_both_formats_say_the_same(world, monkeypatch) -> None:
    monkeypatch.setattr(export, "PAGE", 2)  # and pages join up
    ids = {say(world, "has note", f"{HARD} {number}") for number in range(5)}
    ids |= {say(world, "led by", name, key="led_by") for name in ("Ana", "Bo")}

    turtle, counts, file = exported(world)
    jsonld, again, _ = exported(world, ExportFormat.JSONLD)

    assert isomorphic(turtle, jsonld)
    assert counts == again
    facts = set(turtle.subjects(RDF.type, RDF.Statement))
    assert {node(i) for i in ids} < facts
    assert len(facts) == counts.facts == len(ids) + 1  # and what it is called
    assert file.endswith(f"\n# Complete: {counts.facts} facts, {counts.things} things.\n")


def test_the_export_of_a_past_moment(world, clock) -> None:
    before = clock.now
    ana = say(world, "led by", "Ana", key="led_by", valid_from_text="2025-01")
    clock.tick(days=10)
    said = StatementInput(
        subject_name="Apollo",
        phrase="led by",
        predicate_key="led_by",
        value="Bo",
        valid_from_text="2025-06",
    )
    bo = world.assert_input(WS, said, **PERSON).fact.id
    [apollo] = world.search_entities(WS, q="Apollo")
    world.change_entity(WS, apollo.id, label="Artemis", actor="user:a")

    then, counts, _ = exported(world, as_of=before)
    assert counts.facts == 2  # and what it is called
    assert plain(then, "led_by") == {"Ana"}  # not withdrawn yet, and no end known
    assert graph_label(then) == {"Apollo"}
    assert then.value(node(bo), RDF.type) is None

    now, _, _ = exported(world)
    assert str(now.value(node(ana), scf("state"))) == "replaced"
    assert plain(now, "led_by") == {"Bo"}
    assert graph_label(now) == {"Artemis"}
    earlier, _, _ = exported(world, at=datetime(2025, 2, 1, tzinfo=UTC))
    assert plain(earlier, "led_by") == {"Ana"}


def graph_label(graph: Graph) -> set[str]:
    return {str(label) for label in graph.objects(None, RDFS.label)}


def test_a_dispute_known_then_is_a_dispute_in_a_past_export(world, clock) -> None:
    sides = [say(world, "led by", name, key="led_by") for name in ("Ana", "Bo")]
    then = clock.now
    clock.tick(days=1)
    world.retract(WS, sides[1], actor="user:a")

    past, _, _ = exported(world, as_of=then)
    now, _, _ = exported(world)

    assert len(set(past.subjects(scf("disputed"), Literal(True)))) == 2
    assert plain(past, "led_by") == set()
    assert plain(now, "led_by") == {"Ana"}


def test_a_dispute_that_follows_from_another_relation(world) -> None:
    world.create_relation(
        WS, key="owned_by", label="owned by", kind=RelationKind.STATE, sub_property_of="led_by"
    )
    say(world, "led by", "Ana", key="led_by")
    say(world, "owned by", "Bo", key="owned_by")

    graph, _, _ = exported(world)

    disputed = {fact_id for c in world.conflicts(WS) for fact_id in c.fact_ids}
    assert len(disputed) == 2
    assert set(graph.subjects(scf("disputed"), Literal(True))) == {node(i) for i in disputed}


def test_what_the_vocabulary_rules_out_is_disputed_too(world) -> None:
    """Both ways at once, the wrong kind of thing, and two kinds that exclude each other."""
    world.create_class(WS, key="place", label="Place")
    world.create_class(WS, key="person", label="Person", disjoint_with=["place"])
    for key, more in (("under", {"asymmetric": True}), ("hosts", {})):
        world.create_relation(WS, key=key, label=key, kind=RelationKind.STATE, **more)
    say(world, "under", "Bo", key="under", subject="Ana", thing=True)
    say(world, "under", "Ana", key="under", subject="Bo", thing=True)
    say(world, "hosts", "a party", key="hosts", subject="Cy", subject_type="person")
    hosts = world.get_relation(WS, "hosts")
    world.update_relation(WS, replace(hosts, domain_class="place"))
    for kind in ("person", "place"):
        say(world, "is a", kind, subject="Di")
    refresh_links(world, WS)
    say(world, "is hosted in", "Berlin")

    conflicts = world.conflicts(WS)
    assert {c.kind for c in conflicts} == {"both_ways", "wrong_kind", "exclusive_kinds"}
    disputed = {node(fact_id) for c in conflicts for fact_id in c.fact_ids}
    assert set(exported(world)[0].subjects(scf("disputed"), Literal(True))) == disputed

    [apart] = [c for c in conflicts if c.kind == "exclusive_kinds"]
    world.dismiss_conflict(WS, apart.key, actor="user:a")
    left = disputed - {node(fact_id) for fact_id in apart.fact_ids}
    assert set(exported(world)[0].subjects(scf("disputed"), Literal(True))) == left


def test_merged_things_are_one_and_a_marker_is_no_quote(world, clock) -> None:
    say(world, "is hosted in", "Berlin")
    noted = say(world, "is owned by", "Ana", subject="Apollo Project")
    world.repository.insert_evidence(
        WS,
        fact_id=noted,
        source_ref="user:a",
        chunk_index=0,
        quote=ALSO_ENTERED,
        start_offset=0,
        end_offset=0,
        doc_time=None,
        now=clock.now,
    )
    first, second = (world.search_entities(WS, q=q)[0] for q in ("Apollo", "Apollo Project"))
    if first.id == second.id:
        first = next(e for e in world.search_entities(WS, q="Apollo") if e.id != second.id)
    world.merge_entities(WS, survivor_id=first.id, merged_id=second.id, actor="u", reason="same")

    graph, _, _ = exported(world)

    survivor = URIRef(f"{BASE}thing:{first.id}")
    assert set(graph.subject_objects(OWL.sameAs)) == {
        (URIRef(f"{BASE}thing:{second.id}"), survivor)
    }
    assert set(graph.objects(None, RDF.subject)) == {survivor}
    assert graph.value(node(noted), PROV.hadPrimarySource) is None


@pytest.mark.parametrize("format", list(ExportFormat))
def test_what_was_removed_is_not_in_it(factory, clock, format) -> None:
    with factory() as session:
        world = WorldModelService(WorldRepository(session, removal_key=lambda: b"k"), clock=clock)
        kept = say(world, "is hosted in", "Berlin")
        gone = say(world, "costs", "zanzibarite")
        clock.tick(days=1)
        plan = plan_removal(world, WS, gone)
        remove_fact(world, WS, gone, digest=plan.digest, reason_kind="other", actor="user:admin")
        session.commit()

        for as_of in (None, T0):  # nor in one of before it was removed
            graph, counts, file = exported(world, format, as_of=as_of)
            assert counts.facts == 2  # and what it is called
            assert "zanzibarite" not in file and "[removed]" not in file
            assert str(gone) not in file
            assert graph.value(node(kept), RDF.type) is not None


@pytest.mark.parametrize("format", list(ExportFormat))
def test_the_vocabulary_is_owl(service, format) -> None:
    service.create_class(WS, key="agent", label="Agent")
    service.create_class(WS, key="team", label="Team", parent_keys=["agent"])
    service.create_class(
        WS, key="person", label='A "person"', parent_keys=["agent"], disjoint_with=["team"]
    )
    service.create_relation(
        WS,
        key="leads",
        label="leads",
        kind=RelationKind.STATE,
        domain_class="person",
        range_class="team",
        functional=True,
    )
    service.create_relation(
        WS, key="led_by", label="led by", kind=RelationKind.STATE, inverse_of="leads"
    )
    service.create_relation(
        WS,
        key="near",
        label="near",
        kind=RelationKind.ETERNAL,
        range_class="team",
        symmetric=True,
        transitive=True,
    )
    service.create_relation(
        WS, key="heads", label="heads", kind=RelationKind.STATE, sub_property_of="leads"
    )
    counts = Counts()

    graph = read("".join(export_vocabulary(service, WS, format=format, counts=counts)), format)

    def kind(key: str) -> URIRef:
        return URIRef(f"{BASE}kind:{key}")

    def relation(key: str) -> URIRef:
        return URIRef(f"{BASE}relation:{key}")

    assert set(graph.subjects(RDF.type, OWL.Class)) == {
        kind(k) for k in ("agent", "team", "person")
    }
    assert str(graph.value(kind("person"), RDFS.label)) == 'A "person"'
    assert set(graph.objects(kind("person"), RDFS.subClassOf)) == {kind("agent")}
    assert set(graph.objects(kind("person"), OWL.disjointWith)) == {kind("team")}
    leads = set(graph.predicate_objects(relation("leads")))
    assert {
        (RDF.type, OWL.ObjectProperty),
        (RDFS.domain, kind("person")),
        (RDFS.range, kind("team")),
        (scf("oneValueAtATime"), Literal("true", datatype=XSD.boolean)),
        (scf("relationKind"), Literal("state")),
    } <= leads
    assert graph.value(relation("led_by"), OWL.inverseOf) == relation("leads")
    assert graph.value(relation("heads"), RDFS.subPropertyOf) == relation("leads")
    assert {OWL.SymmetricProperty, OWL.TransitiveProperty} <= set(
        graph.objects(relation("near"), RDF.type)
    )
    assert set(graph.objects(relation("known_as"), RDF.type)) == {OWL.DatatypeProperty}
    relations = set(graph.subjects(scf("relationKind")))
    # The two built-in relations come with them.
    own = {"leads", "led_by", "near", "heads"}
    assert relations == {relation(key) for key in own | {"known_as", "label"}}
    assert counts.things == 3 + len(relations)


def test_an_address_of_a_standard_vocabulary_is_used_when_it_is_one(service) -> None:
    good = "https://schema.example/Person"
    for key, iri in (("person", good), ("team", "not one"), ("agent", "x:y> . <z")):
        service.repository.insert_class(WS, ClassDef(key=key, label=key, iri=iri), now=T0)
    service.repository.insert_relation(
        WS, RelationDef(key="knows", label="knows", kind=RelationKind.STATE), now=T0
    )
    file = "".join(export_vocabulary(service, WS, format=ExportFormat.TURTLE, counts=Counts()))
    assert set(read(file, ExportFormat.TURTLE).subjects(RDF.type, OWL.Class)) == {
        URIRef(good),
        URIRef(f"{BASE}kind:team"),
        URIRef(f"{BASE}kind:agent"),
    }


def test_another_workspace_is_not_in_it(world) -> None:
    say(world, "is hosted in", "Berlin")
    _, counts, file = exported(world, ExportFormat.JSONLD, workspace_id=WS2)
    assert (counts.facts, counts.things, json.loads(file)) == (0, 0, {"@graph": []})


def test_100_000_facts_are_not_held_in_memory(pg_database: Engine) -> None:
    factory = sessionmaker(bind=pg_database, class_=Session)
    with factory() as session:
        session.add(Workspace(id=WS, name="W", slug="w"))
        session.flush()
        WorldModelService(WorldRepository(session)).create_relation(
            WS, key="led_by", label="led by", kind=RelationKind.STATE, functional=True
        )
        session.execute(
            text(
                "INSERT INTO world_entity (id, workspace_id, label, described, created_at, "
                "updated_at) SELECT gen_random_uuid(), :ws, 'Thing ' || n, false, now(), now() "
                "FROM generate_series(1, 20000) n"
            ),
            {"ws": WS},
        )
        # One fact in ten is of a relation with one value at a time, twice for each thing.
        session.execute(
            text(
                "INSERT INTO world_fact (id, workspace_id, subject_id, phrase, predicate_key, "
                "value, layer, qualifiers, confidence, valid_from_precision, valid_to_precision, "
                "end_derived, end_after_period, source_kind, actor, dedup_key, created_at, "
                "updated_at) SELECT gen_random_uuid(), :ws, e.id, "
                "CASE WHEN n = 0 AND e.r <= 10000 THEN 'led by' ELSE 'has note' END, "
                "CASE WHEN n = 0 AND e.r <= 10000 THEN 'led_by' END, "
                "'Value ' || e.r || ' ' || n || repeat(' x', 100), 'typed', '{}', 1, 'unknown', "
                "'unknown', false, false, 'person', 'user:a', md5(e.r || ':' || n), now(), now() "
                "FROM (SELECT id, row_number() OVER () r FROM world_entity) e, "
                "generate_series(0, 4) n"
            ),
            {"ws": WS},
        )
        session.commit()
        service = WorldModelService(WorldRepository(session))
        counts, now = Counts(), datetime.now(UTC)
        tracemalloc.start()
        try:
            written = sum(
                len(piece)
                for piece in export_facts(
                    service, WS, format=ExportFormat.TURTLE, counts=counts, at=now, as_of=now
                )
            )
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert (counts.facts, counts.things) == (100_000, 20_000)
    assert peak < 100 * 1024 * 1024
    assert peak < written / 2
