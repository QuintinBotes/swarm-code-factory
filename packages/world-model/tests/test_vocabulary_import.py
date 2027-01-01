"""Importing a vocabulary (#787): what a file gives, the preview, the import and taking it out."""

from __future__ import annotations

import json
import urllib.request
import uuid
from dataclasses import replace
from typing import Any

import pytest
from conftest import WS, WS2, FakeClock
from rdflib import Graph
from rdflib.compare import isomorphic
from rdflib.plugins.parsers import jsonld as jsonld_parser
from rdflib.plugins.shared.jsonld import util as jsonld_util
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_db.models import Workspace
from scf_db.models.world import WorldDatabase, WorldTableLink
from scf_world import (
    ClassDef,
    ConflictError,
    NotFoundError,
    ProposalStatus,
    RelationDef,
    RelationKind,
    SourceKind,
    StatementInput,
    ValueType,
    WorldModelService,
    WorldRepository,
    WorldValidationError,
    linking,
)
from scf_world import vocabulary_file as files
from scf_world.export import Counts, ExportFormat, export_vocabulary
from scf_world.vocabulary_file import FileFormat, VocabularyFile, read_vocabulary
from scf_world.vocabulary_import import (
    Entry,
    ImportPlan,
    ImportResult,
    apply_import,
    list_imports,
    packs,
    preview_import,
    take_out,
)

HEAD = """
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
@prefix dct: <http://purl.org/dc/terms/> .
@prefix : <http://example.test/v#> .
"""
SMALL = f"""{HEAD}
<http://example.test/v> a owl:Ontology ; dct:title "A small one" ; dct:license "CC0-1.0" ;
    owl:imports <http://example.test/other> .
:Agent a owl:Class ; rdfs:label "Akteur"@de , "Agent"@en .
:Person a rdfs:Class ; rdfs:subClassOf :Agent , [ a owl:Restriction ; owl:onProperty :worksFor ] ;
    rdfs:comment "Someone." ; owl:disjointWith :Company .
:Company a owl:Class ; rdfs:subClassOf :Agent , :Elsewhere .
:Building a owl:Class . :Idea a owl:Class .
[] a owl:AllDisjointClasses ; owl:members ( :Person :Building :Idea ) .
:worksFor a owl:ObjectProperty , owl:FunctionalProperty , owl:AsymmetricProperty ;
    rdfs:domain :Person ; rdfs:range :Company ; owl:inverseOf :employs ;
    rdfs:subPropertyOf :knows .
:employs a owl:ObjectProperty .
:knows a owl:ObjectProperty , owl:SymmetricProperty , owl:TransitiveProperty ;
    rdfs:range owl:Thing .
:email a owl:InverseFunctionalProperty ; rdfs:range xsd:string .
:either rdfs:domain [ owl:unionOf ( :Person :Company ) ] ; a rdf:Property .
:both a rdf:Property ; rdfs:domain :Person , :Company .
:ann a :Person ; :knows :bob .
"""


def turtle(text: str) -> VocabularyFile:
    return read_vocabulary((HEAD + text).encode(), "turtle")


def preview(service: WorldModelService, file: VocabularyFile, hash: str = "h1") -> ImportPlan:
    return preview_import(service, WS, file, hash=hash)


def put(
    service: WorldModelService,
    file: VocabularyFile,
    *,
    hash: str = "h1",
    theirs: tuple[Entry, ...] = (),
    version: str | None = None,
) -> ImportResult:
    return apply_import(
        service,
        WS,
        file,
        hash=hash,
        name="a file",
        version=version or preview(service, file, hash).version,
        use_theirs=theirs,
        actor_id=None,
    )


def exported(
    service: WorldModelService, workspace: uuid.UUID, format: ExportFormat = ExportFormat.TURTLE
) -> str:
    return "".join(export_vocabulary(service, workspace, format=format, counts=Counts()))


# --- what a file gives ------------------------------------------------------ #


def test_owl_and_rdfs_become_kinds_relations_and_rules(service: WorldModelService) -> None:
    file = read_vocabulary(SMALL.encode(), "turtle")
    assert (file.name, file.licence) == ("A small one", "CC0-1.0")
    assert file.source == "http://example.test/v"
    assert file.imports == ["http://example.test/other"]

    plan = preview(service, file)
    assert preview(service, file).version == plan.version
    assert plan.different == {}
    assert service.list_classes(WS) == [], "a preview changes nothing"

    result = put(service, file)

    assert (result.created, result.added) == (True, 11)
    kinds = {kind.key: kind for kind in service.list_classes(WS)}
    # Its English label, or else its name.
    assert {key: kind.label for key, kind in kinds.items()} == {
        "agent": "Agent",
        "person": "person",
        "company": "company",
        "building": "building",
        "idea": "idea",
    }
    assert kinds["person"].parent_keys == ("agent",)
    assert kinds["person"].iri == "http://example.test/v#Person"
    excluded = {frozenset((k, other)) for k, kind in kinds.items() for other in kind.disjoint_with}
    assert excluded == {
        frozenset(pair)
        for pair in [
            ("person", "company"),
            ("person", "building"),
            ("person", "idea"),
            ("building", "idea"),
        ]
    }
    relations = {entry.key: entry for entry in service.list_relations(WS)}
    works_for = relations["works_for"]
    assert (works_for.domain_class, works_for.range_class) == ("person", "company")
    assert (works_for.functional, works_for.inverse_of) == (True, "employs")
    assert (works_for.asymmetric, works_for.irreflexive) == (True, False)
    assert works_for.sub_property_of == "knows"
    assert (relations["knows"].symmetric, relations["knows"].transitive) == (True, True)
    assert relations["knows"].range_class is None
    assert (relations["email"].range_class, relations["email"].inverse_functional) == (
        "value",
        True,
    )
    assert relations["both"].domain_class is None

    unused = {item.what: item.count for item in plan.unused}
    assert unused == {
        "owl:Restriction": 1,
        "owl:unionOf": 1,
        "rdfs:comment": 1,
        "more than one rdfs:domain": 1,
        "facts about things, which an import of a vocabulary leaves": 2,
        "a kind or relation that isn't in the file or here": 1,
    }


def test_json_ld_is_read_and_written_by_pythons_own_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reader that checked the file reads it, `@json` values included."""
    for module in (jsonld_parser, jsonld_util):
        monkeypatch.setattr(module, "orjson", None)
    document = {
        "@context": {"v": {"@id": "http://example.test/value", "@type": "@json"}},
        "@id": "http://example.test/Agent",
        "@type": "http://www.w3.org/2002/07/owl#Class",
        "v": ["a", 1, [2]],
    }
    read = read_vocabulary(json.dumps(document).encode(), "json-ld")
    assert [kind.address for kind in read.kinds] == ["http://example.test/Agent"]


@pytest.mark.parametrize("format", ["turtle", "xml", "json-ld"])
def test_the_three_formats_say_the_same(format: FileFormat) -> None:
    data = Graph().parse(data=SMALL, format="turtle").serialize(format=format, encoding="utf-8")
    assert read_vocabulary(data, format) == read_vocabulary(SMALL.encode(), "turtle")


def test_names_that_give_no_key_or_the_same_key() -> None:
    file = turtle(
        '<http://a.test/人> a owl:Class ; rdfs:label "人"@zh , "Human being"@en-GB .'
        "<http://a.test/Thing-One> a owl:Class . <http://b.test/thing_one> a owl:Class ."
        '<http://a.test/地方> a owl:Class ; rdfs:label "地方"@zh .'
        ":knownAs a rdf:Property . :label a rdf:Property ."
    )
    assert {kind.address: kind.key for kind in file.kinds} == {
        "http://a.test/人": "human_being",
        "http://a.test/Thing-One": "thing_one",
        "http://b.test/thing_one": "thing_one_2",
        "http://a.test/地方": "entry",
    }
    # A key that SCF wrote is kept, once.
    twice = turtle(
        ":A a owl:Class ; <urn:scf:vocab:key> 'one' . :B a owl:Class ; <urn:scf:vocab:key> 'one' ."
    )
    assert [kind.key for kind in twice.kinds] == ["one", "b"]
    # `known_as` and `label` are SCF's own relations.
    assert [relation.key for relation in file.relations] == ["known_as_2", "label_2"]


# --- a file that is hostile, or broken --------------------------------------- #


@pytest.fixture
def no_fetch(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    asked: list[str] = []

    def refuse(request: Any, *_: Any, **__: Any) -> None:
        asked.append(str(getattr(request, "full_url", request)))
        raise OSError("no internet")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr("rdflib.parser._urlopen", refuse)
    monkeypatch.setattr("socket.socket.connect", refuse)
    return asked


ENTITY = """<?xml version="1.0"?>
<!DOCTYPE rdf:RDF [{doctype}]>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
  xmlns:rdfs="http://www.w3.org/2000/01/rdf-schema#">
<rdfs:Class rdf:about="http://a.test/A"><rdfs:label>{text}</rdfs:label></rdfs:Class></rdf:RDF>"""


def test_a_file_that_names_an_address_fetches_nothing(no_fetch: list[str], tmp_path: Any) -> None:
    assert turtle("[] owl:imports <http://a.test/b> . :A a owl:Class .").imports == [
        "http://a.test/b"
    ]
    secret = tmp_path / "secret"
    secret.write_text("the content of a file")
    for document in (
        {"@context": "http://a.test/context.jsonld", "@id": "x"},
        {"@graph": [{"@context": [{"a": "http://a"}, "http://a.test/c"]}]},
        {"@context": {"@version": 1.1, "@import": "http://a.test/c"}},
        {"@context": [["http://a.test/c"]]},
        {"@context": [{"a": "http://a"}, [[], [secret.as_uri()]]]},
        {"@context": {"a": {"@id": "http://a", "@context": [[secret.as_uri()]]}}},
    ):
        with pytest.raises(WorldValidationError, match="fetches nothing"):
            read_vocabulary(json.dumps(document).encode(), "json-ld")
    for address in ("http://a.test/x", secret.as_uri()):
        said = ENTITY.format(doctype=f'<!ENTITY x SYSTEM "{address}">', text="a&x;b")
        assert "content" not in read_vocabulary(said.encode(), "xml").model_dump_json()
        said = ENTITY.format(doctype=f'<!ENTITY % x SYSTEM "{address}"> %x;', text="a")
        with pytest.raises(WorldValidationError, match="parameter entities"):
            read_vocabulary(said.encode(), "xml")
    assert no_fetch == []


def test_nothing_is_fetched_when_the_check_misses_it(
    no_fetch: list[str], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(files, "_refuse_outside_context", lambda value: None)
    context = tmp_path / "context.jsonld"
    context.write_text('{"@context": {"a": "http://a.test/a"}}')
    for address in ("http://a.test/c", context.as_uri(), str(context)):
        for given in (address, [[address]], {"@version": 1.1, "@import": address}):
            document = json.dumps({"@context": given, "@id": "http://a.test/x", "a": "b"})
            with pytest.raises(WorldValidationError, match="fetches nothing"):
                read_vocabulary(document.encode(), "json-ld")
    assert no_fetch == []


@pytest.mark.parametrize("bad", ["\\u0000", "\\ud800"])
def test_a_character_that_cannot_be_kept_is_refused(bad: str) -> None:
    with pytest.raises(WorldValidationError, match="isn't text"):
        turtle(f':A a owl:Class ; rdfs:label "a{bad}b" .')


def test_a_kind_called_value_gets_another_key(service: WorldModelService) -> None:
    file = turtle(":Value a owl:Class . :costs a owl:ObjectProperty ; rdfs:range :Value .")
    assert [kind.key for kind in file.kinds] == ["value_2"]
    assert any("'value'" in item.what for item in file.unused)
    put(service, file)
    assert {r.key: r.range_class for r in service.list_relations(WS)}["costs"] == "value_2"


def test_a_file_that_expands_is_refused() -> None:
    doctype = '<!ENTITY a0 "aaaaaaaaaa">' + "".join(
        f'<!ENTITY a{n} "{f"&a{n - 1};" * 10}">' for n in range(1, 10)
    )
    with pytest.raises(WorldValidationError, match="entities inside entities"):
        read_vocabulary(ENTITY.format(doctype=doctype, text="&a9;").encode(), "xml")
    for encoding in ("utf-16", "cp037"):
        said = ENTITY.format(doctype=doctype, text="&a9;")
        said = said.replace('version="1.0"', f'version="1.0" encoding="{encoding}"')
        with pytest.raises(WorldValidationError, match=r"not in UTF-8|can't be read"):
            read_vocabulary(said.encode(encoding), "xml")
    many = "".join(f'<!ENTITY a{n} "b">' for n in range(1_001))
    with pytest.raises(WorldValidationError, match="more than 1,000 entities"):
        read_vocabulary(ENTITY.format(doctype=many, text="a").encode(), "xml")
    one = ENTITY.format(doctype=f"<!ENTITY a '{'a' * 100_000}'>", text="&a;" * 200)
    with pytest.raises(WorldValidationError, match="far larger"):
        read_vocabulary(one.encode(), "xml")
    # The entities an editor writes for its prefixes are fine.
    fine = ENTITY.format(doctype='<!ENTITY owl "http://www.w3.org/2002/07/owl#">', text="A &owl;")
    assert read_vocabulary(fine.encode(), "xml").kinds[0].label.startswith("A http")


def test_a_huge_or_broken_file_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(WorldValidationError, match="5 MB"):
        read_vocabulary(b"#" * (files.MAX_BYTES + 1), "turtle")
    with pytest.raises(WorldValidationError, match="line 9"):
        turtle("\n:A a nope:Class .")
    with pytest.raises(WorldValidationError, match="line 2"):
        read_vocabulary(b'{"@id":\n nope}', "json-ld")
    with pytest.raises(WorldValidationError, match="line 1"):
        read_vocabulary(b"<rdf>", "xml")
    with pytest.raises(WorldValidationError):
        read_vocabulary(b"\xff\xfe\x00", "turtle")
    with pytest.raises(WorldValidationError, match=r"too deep|can't be read"):
        read_vocabulary(b"[" * 200_000, "json-ld")
    with pytest.raises(WorldValidationError, match=r"too deep|can't be read"):
        turtle(":a :b " + "[ :b " * 50_000)
    with pytest.raises(WorldValidationError, match="no kinds or relations"):
        turtle(":a :b :c .")
    with pytest.raises(WorldValidationError, match="without an end"):
        turtle(
            ":A a owl:Class . [] a owl:AllDisjointClasses ; owl:members _:l ."
            "_:l rdf:first :A ; rdf:rest _:l ."
        )
    monkeypatch.setattr(files, "MAX_TRIPLES", 3)
    with pytest.raises(WorldValidationError, match="more than 3 things"):
        turtle(":A a owl:Class . :B a owl:Class . :C a owl:Class . :D a owl:Class .")
    monkeypatch.setattr(files, "MAX_TRIPLES", 100)
    monkeypatch.setattr(files, "MAX_ENTRIES", 1)
    with pytest.raises(WorldValidationError, match="more than 1 kinds"):
        turtle(":A a owl:Class . :B a owl:Class .")


def test_a_loop_is_refused_before_anything_changes(service: WorldModelService) -> None:
    loop = turtle(":A rdfs:subClassOf :B . :B rdfs:subClassOf :C . :C rdfs:subClassOf :A .")
    with pytest.raises(WorldValidationError, match="above itself: a, b, c"):
        preview(service, loop)
    relations = turtle(":p rdfs:subPropertyOf :q . :q rdfs:subPropertyOf :p .")
    with pytest.raises(WorldValidationError, match="above itself: p, q"):
        preview(service, relations)
    assert service.list_classes(WS) == []


# --- what is there stays ----------------------------------------------------- #


@pytest.fixture
def mine(service: WorldModelService) -> WorldModelService:
    service.create_class(WS, key="agent", label="Agent", iri="http://example.test/v#Agent")
    service.create_class(WS, key="person", label="Our people")
    service.create_class(WS, key="human", label="Human", iri="http://example.test/v#Building")
    service.create_relation(
        WS, key="works_for", label="works for", kind=RelationKind.STATE, domain_class="person"
    )
    return service


def test_what_differs_stays_unless_a_person_chooses_theirs(mine: WorldModelService) -> None:
    file = read_vocabulary(SMALL.encode(), "turtle")
    plan = preview(mine, file)
    # `agent` is the same; `human` has the file's address, whatever its key.
    assert set(plan.different) == {
        Entry("class", "person"),
        Entry("class", "human"),
        Entry("relation", "works_for"),
    }
    assert Entry("class", "building") not in plan.new
    before, theirs = plan.different[Entry("class", "person")]
    assert (before.label, theirs.label) == ("Our people", "person")

    result = put(mine, file, theirs=(Entry("relation", "works_for"),))

    kinds = {kind.key: kind for kind in mine.list_classes(WS)}
    assert kinds["person"] == before
    assert kinds["human"].label == "Human"
    relation = mine.get_relation(WS, "works_for")
    assert relation is not None and relation.range_class == "company"
    # What is new names the workspace's own entry for the file's `Building`.
    assert "human" in kinds["idea"].disjoint_with
    [change] = result.changes
    assert (change.old.key, change.new.key) == ("works_for", "works_for")


def test_only_a_difference_can_be_chosen(mine: WorldModelService) -> None:
    file = read_vocabulary(SMALL.encode(), "turtle")
    with pytest.raises(WorldValidationError, match="nothing differs for 'agent'"):
        put(mine, file, theirs=(Entry("class", "agent"),))


def test_a_vocabulary_that_changed_since_the_preview_is_not_touched(
    mine: WorldModelService,
) -> None:
    file = read_vocabulary(SMALL.encode(), "turtle")
    version = preview(mine, file).version
    mine.create_class(WS, key="new", label="New")
    with pytest.raises(ConflictError, match="changed since the preview"):
        put(mine, file, version=version)
    assert {kind.key for kind in mine.list_classes(WS)} == {"agent", "person", "human", "new"}


def test_a_choice_that_makes_a_loop_is_refused_whole(service: WorldModelService) -> None:
    service.create_class(WS, key="a", label="a")
    service.create_class(WS, key="b", label="b", parent_keys=["a"])
    file = turtle(":A a owl:Class ; rdfs:subClassOf :B . :B a owl:Class . :C a owl:Class .")
    with pytest.raises(WorldValidationError, match="above itself: a, b"):
        put(service, file, theirs=(Entry("class", "a"),))
    assert {kind.key for kind in service.list_classes(WS)} == {"a", "b"}
    assert list_imports(service, WS) == []


def test_the_facts_follow_a_relation_that_is_replaced(mine: WorldModelService) -> None:
    for name, since in (("Acme", "2020"), ("Globex", "2022")):
        mine.assert_input(
            WS,
            StatementInput(
                phrase="works for",
                predicate_key="works_for",
                subject_name="Ann",
                object_name=name,
                valid_from_text=since,
            ),
            source_kind=SourceKind.PERSON,
            actor="u1",
        )
    put(
        mine,
        read_vocabulary(SMALL.encode(), "turtle"),
        theirs=(Entry("relation", "works_for"),),
    )
    facts = mine.repository.query_facts(
        WS, at=mine._now(), as_of=mine._now(), predicate_key="works_for"
    )
    assert len(facts) == 1, "one value at a time now, so the first one ended"


# --- again, and out ----------------------------------------------------------- #


def test_the_same_file_again_changes_nothing(service: WorldModelService) -> None:
    file = read_vocabulary(SMALL.encode(), "turtle")
    first = put(service, file)
    again = preview(service, file)
    assert (again.already, again.new, again.different) == (first.row.id, {}, {})
    second = put(service, file)
    assert (second.created, second.row.id) == (False, first.row.id)
    # The same words in another file are not new either.
    other = preview(service, file, "h2")
    assert (other.new, other.different) == ({}, {})
    [(row, entries)] = list_imports(service, WS)
    assert (row.id, entries) == (first.row.id, 11)


def test_the_same_file_again_puts_back_what_is_missing(service: WorldModelService) -> None:
    file = read_vocabulary(SMALL.encode(), "turtle")
    first = put(service, file)
    service.delete_relation(WS, "email")
    [building] = [kind for kind in service.list_classes(WS) if kind.key == "building"]
    service.update_class(WS, replace(building, label="House"))

    again = preview(service, file)
    email, changed = Entry("relation", "email"), Entry("class", "building")
    assert (again.already, set(again.new), set(again.different)) == (
        first.row.id,
        {email},
        {changed},
    )
    with pytest.raises(ConflictError, match="look at it again"):
        put(service, file, version="an old one")
    second = put(service, file, theirs=(changed,))
    assert (second.created, second.added, len(second.changes)) == (False, 1, 1)
    assert [(row.id, n) for row, n in list_imports(service, WS)] == [(first.row.id, 11)]
    assert (preview(service, file).new, preview(service, file).different) == ({}, {})

    # What was put back, and what is the file's again, goes with the rest.
    take_out(service, WS, first.row.id)
    assert (service.list_classes(WS), list_imports(service, WS)) == ([], [])


def test_an_import_goes_only_when_nothing_uses_it(service: WorldModelService) -> None:
    service.create_class(WS, key="mine", label="Mine")
    row = put(service, read_vocabulary(SMALL.encode(), "turtle")).row
    fact = service.assert_input(
        WS,
        StatementInput(
            phrase="employs",
            predicate_key="employs",
            subject_name="Acme",
            subject_type="company",
            object_name="Ann",
        ),
        source_kind=SourceKind.PERSON,
        actor="u1",
    ).fact
    service.update_class(WS, ClassDef(key="mine", label="Mine", parent_keys=("agent",)))
    service.create_relation(
        WS, key="led_by", label="led by", kind=RelationKind.STATE, sub_property_of="knows"
    )

    with pytest.raises(ConflictError) as refused:
        take_out(service, WS, row.id)
    said = str(refused.value)
    assert "things of the kind 'company'" in said and "facts that say 'employs'" in said
    assert "the kind 'mine'" in said and "the relation 'led_by'" in said
    assert len(service.list_classes(WS)) == 6

    service.retract(WS, fact.id, actor="u1")
    service.change_entity(WS, fact.subject_id, type_key="mine", actor="u1")
    service.delete_relation(WS, "led_by")
    service.update_class(WS, ClassDef(key="mine", label="Mine"))
    _, removed = take_out(service, WS, row.id)

    assert len(removed) == 11
    assert [kind.key for kind in service.list_classes(WS)] == ["mine"]
    assert [relation.key for relation in service.list_relations(WS)] == ["known_as", "label"]
    assert list_imports(service, WS) == []
    with pytest.raises(NotFoundError):
        take_out(service, WS, row.id)
    assert put(service, read_vocabulary(SMALL.encode(), "turtle")).added == 11


def test_an_entry_a_person_changed_keeps_its_import_in(
    service: WorldModelService, clock: FakeClock
) -> None:
    row = put(service, turtle(":A a owl:Class . :B a owl:Class .")).row
    clock.tick(minutes=1)
    service.update_class(WS, ClassDef(key="a", label="Mine now"))
    with pytest.raises(ConflictError, match="the kind 'a', which was changed since") as refused:
        take_out(service, WS, row.id)
    assert "'b'" not in str(refused.value)
    # Whoever wants it gone removes that entry first, which is recorded on its own.
    service.delete_class(WS, "a")
    assert [entry.key for entry in take_out(service, WS, row.id)[1]] == ["b"]


def test_the_links_to_an_import_go_with_it(service: WorldModelService, session: Session) -> None:
    row = put(service, turtle(":A a owl:Class . :B a owl:Class . :r a owl:ObjectProperty .")).row
    linking.make_link(
        service, WS, kind="class", phrase="an a", target_key="a", inverse=False, decided_by="u1"
    )
    suggested = [
        service.repository.insert_proposal(
            WS,
            kind="link",
            payload={"kind": kind, "phrase": f"public.{key}", "target_key": key},
            proposer_kind=SourceKind.RULE,
            proposer=linking.LINK_ACTOR,
            rationale="",
            gate={},
            now=service._now(),
        ).id
        for kind, key in (("table", "b"), ("column", "r"))
    ]
    database = WorldDatabase(
        workspace_id=WS,
        name="d",
        host="h",
        port=5432,
        database="d",
        username="u",
        secret_ref="s",
        tls="disable",
    )
    session.add(database)
    session.flush()
    session.add(
        WorldTableLink(
            workspace_id=WS,
            database_id=database.id,
            table_name="public.a",
            type_key="a",
            key_column="name",
            decided_by="u1",
        )
    )
    take_out(service, WS, row.id)
    assert service.repository.phrase_links(WS) == []
    assert session.scalars(select(WorldTableLink)).all() == []
    decided = {item.id: item.status for item in service.list_proposals(WS)}
    assert [decided[one] for one in suggested] == [ProposalStatus.REJECTED] * 2


def test_the_files_version_keeps_what_type_a_value_is(service: WorldModelService) -> None:
    service.create_relation(
        WS,
        key="weighs",
        label="weighs",
        kind=RelationKind.STATE,
        range_class="value",
        value_type=ValueType.AMOUNT,
        value_unit="kg",
    )
    said = turtle(':weighs a owl:DatatypeProperty ; rdfs:label "has the weight" .')
    put(service, said, theirs=(Entry("relation", "weighs"),))
    weighs = service.get_relation(WS, "weighs")
    assert weighs is not None
    assert (weighs.label, weighs.value_type, weighs.value_unit) == (
        "has the weight",
        ValueType.AMOUNT,
        "kg",
    )


def test_choices_are_checked_as_they_will_be_together(service: WorldModelService) -> None:
    put(service, turtle(":A a owl:Class . :B a owl:Class ; rdfs:subClassOf :A ."))
    turned = turtle(":A a owl:Class ; rdfs:subClassOf :B . :B a owl:Class .")
    both = (Entry("class", "a"), Entry("class", "b"))
    put(service, turned, hash="h2", theirs=both)
    assert {k.key: k.parent_keys for k in service.list_classes(WS)} == {"a": ("b",), "b": ()}
    loop = turtle(":B a owl:Class ; rdfs:subClassOf :A .")
    with pytest.raises(WorldValidationError, match="above itself"):
        put(service, loop, hash="h3", theirs=both[1:])


def test_another_workspace_sees_and_removes_nothing(
    service: WorldModelService, session: Session
) -> None:
    row = put(service, read_vocabulary(SMALL.encode(), "turtle")).row
    assert list_imports(service, WS2) == []
    with pytest.raises(NotFoundError):
        take_out(service, WS2, row.id)
    assert preview_import(service, WS2, read_vocabulary(SMALL.encode(), "turtle"), hash="h1").new, (
        "each workspace imports for itself"
    )


# --- with the export, and the packs -------------------------------------------- #


@pytest.mark.parametrize(
    ("written", "format"), [(ExportFormat.TURTLE, "turtle"), (ExportFormat.JSONLD, "json-ld")]
)
def test_an_export_imports_back_the_same(
    mine: WorldModelService, written: ExportFormat, format: FileFormat
) -> None:
    put(mine, read_vocabulary(SMALL.encode(), "turtle"), theirs=(Entry("class", "person"),))
    mine.create_relation(
        WS,
        key="born_in",
        label='born "in"\n— 出生',
        kind=RelationKind.ETERNAL,
        inverse_functional=True,
        range_class="value",
        sub_property_of="known_as",
    )
    mine.create_relation(
        WS, key="joined", label="joined", kind=RelationKind.EVENT, asymmetric=True, irreflexive=True
    )
    file = exported(mine, WS, written)
    theirs = read_vocabulary(file.encode(), format)
    assert theirs.unused == []

    # Into the workspace it is from: nothing is new and nothing differs.
    plan = preview(mine, theirs, "h9")
    assert (plan.new, plan.different, plan.unused) == ({}, {}, [])

    # Into an empty one: the next export is the same file.
    plan = preview_import(mine, WS2, theirs, hash="h9")
    apply_import(
        mine, WS2, theirs, hash="h9", name="x", version=plan.version, use_theirs=(), actor_id=None
    )
    assert plan.unused == []
    again = exported(mine, WS2, written)
    for own in ("known_as", "label"):
        again = again.replace(f"urn:scf:{WS2}:relation:{own}", f"urn:scf:{WS}:relation:{own}")
    assert isomorphic(
        Graph().parse(data=again, format=format), Graph().parse(data=file, format=format)
    )


def test_the_packs_name_their_source_and_licence_and_import_whole(
    service: WorldModelService,
) -> None:
    assert set(packs()) == {"software_teams", "organisation_suppliers"}
    for pack in packs().values():
        assert pack.file.name
        assert (pack.file.source, pack.file.licence) == ("Written for SCF", "Apache-2.0")
        assert (pack.file.unused, pack.file.imports) == ([], [])
        put(service, pack.file, hash=pack.content_hash)
    problems = [p for p in service.check_vocabulary(WS) if p.problem != "unused"]
    assert problems == []
    kinds = {kind.key for kind in service.list_classes(WS)}
    assert kinds >= {"service", "repository", "team", "person", "release", "incident"}
    assert kinds >= {"environment", "requirement", "decision", "company", "department", "role"}
    assert kinds >= {"contract", "supplier", "product", "place"}


def test_two_people_import_the_same_file_at_once(pg_database: Engine) -> None:
    """On Postgres: one of them does it, and the other is told that it changed."""
    from concurrent.futures import ThreadPoolExecutor

    factory = sessionmaker(bind=pg_database, expire_on_commit=False, class_=Session)
    with factory() as s:
        s.add(Workspace(id=WS, name="A", slug="a"))
        s.commit()
    file = read_vocabulary(SMALL.encode(), "turtle")
    with factory() as s:
        version = preview(WorldModelService(WorldRepository(s)), file).version

    def one(_: int) -> str:
        with factory() as s:
            try:
                made = put(WorldModelService(WorldRepository(s)), file, version=version)
            except ConflictError:
                return "changed"
            s.commit()
            return "made" if made.created else "there"

    with ThreadPoolExecutor(4) as pool:
        said = list(pool.map(one, range(4)))
    assert said.count("made") == 1
    with factory() as s:
        service = WorldModelService(WorldRepository(s))
        assert len(service.list_classes(WS)) == 5
        assert [entries for _, entries in list_imports(service, WS)] == [11]


def test_a_fact_waits_for_an_import_that_is_taken_out(pg_database: Engine) -> None:
    """On Postgres: a fact by ids too, which names nothing new."""
    from concurrent.futures import ThreadPoolExecutor

    factory = sessionmaker(bind=pg_database, expire_on_commit=False, class_=Session)
    with factory() as s:
        s.add(Workspace(id=WS, name="A", slug="a"))
        s.commit()
        service = WorldModelService(WorldRepository(s))
        row = put(service, turtle(":r a owl:ObjectProperty .")).row
        thing = service.repository.insert_entity(WS, label="Ada", now=service._now())
        s.commit()

    def say() -> None:
        with factory() as s:
            WorldModelService(WorldRepository(s)).assert_input(
                WS,
                StatementInput(phrase="r", predicate_key="r", subject_id=thing.id, value="x"),
                source_kind=SourceKind.PERSON,
                actor="u1",
            )
            s.commit()

    with ThreadPoolExecutor(1) as pool, factory() as s:
        take_out(WorldModelService(WorldRepository(s)), WS, row.id)
        saying = pool.submit(say)
        with pytest.raises(TimeoutError):
            saying.result(timeout=0.5)
        s.commit()
        with pytest.raises(WorldValidationError, match="unknown"):
            saying.result(timeout=10)


def test_the_largest_vocabulary_is_imported_in_reasonable_time(pg_database: Engine) -> None:
    import time

    factory = sessionmaker(bind=pg_database, expire_on_commit=False, class_=Session)
    kinds = "".join(f":K{n} a owl:Class ; rdfs:subClassOf :K{n // 2} .\n" for n in range(1, 2500))
    relations = "".join(
        f":r{n} a owl:ObjectProperty ; rdfs:domain :K{n} ; rdfs:range :K{n} .\n"
        for n in range(1, 2500)
    )
    with factory() as s:
        s.add(Workspace(id=WS, name="A", slug="a"))
        s.commit()
        service = WorldModelService(WorldRepository(s))
        started = time.monotonic()
        file = turtle(f":K0 a owl:Class .\n{kinds}{relations}")
        assert put(service, file).added == 4999
        s.commit()
        assert len(take_out(service, WS, list_imports(service, WS)[0][0].id)[1]) == 4999
        assert time.monotonic() - started < 120


def test_a_relation_definition_has_no_field_the_import_forgets() -> None:
    """A new column on a kind or a relation has to be read from a file too."""
    # What type a value is, no file says: a relation there is keeps its own.
    given = files.FileRelation.model_fields.keys() | {"id"}
    given |= {"value_type", "value_unit", "value_choices"}
    renamed = {"domain_class": "domain", "range_class": "range", "iri": "address"}
    assert {renamed.get(name, name) for name in RelationDef.__dataclass_fields__} <= given | {
        "address"
    }
