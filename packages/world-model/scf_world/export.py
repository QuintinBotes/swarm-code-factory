"""Everything a workspace's world model knows, as Turtle or JSON-LD (#776).

The file is written while it is read, a thousand facts at a time, so its size is no limit.
A fact is a statement node (an ``rdf:Statement``) that says how it stands: a plan, disputed,
worked out, withdrawn. The plain triple is written beside it only for one that is simply so,
so a tool that reads only plain triples never takes a plan for a fact.

Addresses are ``urn:scf:<workspace>:…``: names, and nothing on the web is promised.
"""

from __future__ import annotations

import enum
import json
import re
import uuid
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from typing import NamedTuple
from urllib.parse import quote

from scf_db.models.world import REMOVED_TEXT
from scf_world.ledger import (
    ALSO_ENTERED,
    ClassDef,
    EntityData,
    EvidenceData,
    FactData,
    Layer,
    RelationDef,
    normalise_phrase,
)
from scf_world.service import Why, WorldModelService, _fact_state
from scf_world.time import ensure_utc

#: Facts, or things, read at a time.
PAGE = 1000

_PREFIXES = {
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
    "owl": "http://www.w3.org/2002/07/owl#",
    "xsd": "http://www.w3.org/2001/XMLSchema#",
    "prov": "http://www.w3.org/ns/prov#",
    # What the standard vocabularies have no word for.
    "scf": "urn:scf:vocab:",
}
#: An absolute address that can stand between angle brackets.
_IRI = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:[^\x00-\x20<>\"{}|\\^`]+")


class ExportFormat(enum.StrEnum):
    TURTLE = "turtle"
    JSONLD = "jsonld"


class Iri(NamedTuple):
    address: str


class Literal(NamedTuple):
    text: str
    datatype: str | None = None


Value = Iri | Literal


@lru_cache(maxsize=256)
def _term(name: str) -> Iri:
    """``owl:Class`` in full."""
    prefix, _, local = name.partition(":")
    return Iri(_PREFIXES[prefix] + local)


def _time(moment: datetime) -> Literal:
    return Literal(ensure_utc(moment).isoformat(), "xsd:dateTime")


_TRUE = Literal("true", "xsd:boolean")


@dataclass(frozen=True)
class Node:
    """One subject with what is said of it."""

    iri: Iri
    said: list[tuple[Iri, Value]] = field(default_factory=list)

    def say(self, name: str | Iri, *values: Value | str | None) -> None:
        """Add each value there is; a plain string is a literal."""
        predicate = name if isinstance(name, Iri) else _term(name)
        self.said.extend(
            (predicate, Literal(value) if isinstance(value, str) else value)
            for value in values
            if value is not None
        )


@dataclass
class Counts:
    """What an export wrote so far."""

    facts: int = 0
    things: int = 0


# --- the two formats ------------------------------------------------------- #


@lru_cache(maxsize=4096)
def _turtle_iri(address: str) -> str:
    for prefix, base in _PREFIXES.items():
        local = address.removeprefix(base)
        if local != address and re.fullmatch(r"[A-Za-z]\w*", local, re.ASCII):
            return f"{prefix}:{local}"
    return f"<{address}>"


def _turtle_term(value: Value) -> str:
    if isinstance(value, Iri):
        return _turtle_iri(value.address)
    # The escapes of a JSON string are all escapes of a Turtle one.
    text = json.dumps(value.text, ensure_ascii=False)
    return f"{text}^^{value.datatype}" if value.datatype else text


def _turtle(nodes: Iterable[Node], counts: Counts) -> Iterator[str]:
    for prefix, base in _PREFIXES.items():
        yield f"@prefix {prefix}: <{base}> .\n"
    for node in nodes:
        if node.said:
            said = " ;\n    ".join(f"{_turtle_term(p)} {_turtle_term(v)}" for p, v in node.said)
            yield f"\n{_turtle_term(node.iri)}\n    {said} .\n"
    yield f"\n# Complete: {counts.facts} facts, {counts.things} things.\n"


def _jsonld_node(node: Node) -> dict[str, object]:
    out: dict[str, object] = {"@id": node.iri.address}
    for predicate, value in node.said:
        said: object
        if isinstance(value, Iri):
            said = {"@id": value.address}
        elif value.datatype:
            said = {"@value": value.text, "@type": _term(value.datatype).address}
        else:
            said = {"@value": value.text}
        of = out.setdefault(predicate.address, [])
        assert isinstance(of, list)
        of.append(said)
    return out


def _jsonld(nodes: Iterable[Node], counts: Counts) -> Iterator[str]:
    # Every address in full, so that no prefix can be mistaken for one.
    yield '{"@graph": ['
    comma = ""
    for node in nodes:
        if node.said:
            yield f"{comma}\n{json.dumps(_jsonld_node(node), ensure_ascii=False)}"
            comma = ","
    yield "\n]}\n"


def _written(nodes: Iterable[Node], counts: Counts, format: ExportFormat) -> Iterator[str]:
    return (_turtle if format is ExportFormat.TURTLE else _jsonld)(nodes, counts)


# --- what is said ---------------------------------------------------------- #


class _Addresses:
    """The address of everything in one workspace."""

    def __init__(
        self, workspace_id: uuid.UUID, classes: list[ClassDef], relations: list[RelationDef]
    ) -> None:
        self._base = f"urn:scf:{workspace_id}:"
        #: The address a kind or relation of a standard vocabulary has there.
        self._standard: dict[tuple[str, str], str] = {
            (kind, entry.key): entry.iri
            for kind, entries in (("kind", classes), ("relation", relations))
            for entry in entries
            if entry.iri and _IRI.fullmatch(entry.iri)
        }

    def of(self, kind: str, name: object) -> Iri:
        """``kind`` is ``fact``, ``thing``, ``quote``, ``kind``, ``relation`` or ``phrase``."""
        standard = self._standard.get((kind, str(name)))
        return Iri(standard or f"{self._base}{kind}:{quote(str(name), safe='')}")

    def predicate(self, fact: FactData) -> Iri:
        if fact.predicate_key is not None:
            return self.of("relation", fact.predicate_key)
        return self.of("phrase", normalise_phrase(fact.phrase))


def export_vocabulary(
    service: WorldModelService, workspace_id: uuid.UUID, *, format: ExportFormat, counts: Counts
) -> Iterator[str]:
    """The kinds and relations as OWL; ``counts.things`` counts them."""
    classes = service.list_classes(workspace_id)
    relations = service.list_relations(workspace_id)
    address = _Addresses(workspace_id, classes, relations)

    def nodes() -> Iterator[Node]:
        for entry in classes:
            node = Node(address.of("kind", entry.key))
            node.say("rdf:type", _term("owl:Class"))
            node.say("rdfs:label", entry.label)
            node.say("scf:key", entry.key)
            node.say("rdfs:subClassOf", *(address.of("kind", key) for key in entry.parent_keys))
            node.say("owl:disjointWith", *(address.of("kind", key) for key in entry.disjoint_with))
            counts.things += 1
            yield node
        for relation in relations:
            counts.things += 1
            yield _relation_node(relation, address)

    return _written(nodes(), counts, format)


def _relation_node(relation: RelationDef, address: _Addresses) -> Node:
    node = Node(address.of("relation", relation.key))
    if relation.range_class == "value":
        node.say("rdf:type", _term("owl:DatatypeProperty"))
        node.say("rdfs:range", _term("rdfs:Literal"))
    elif relation.range_class is not None:
        node.say("rdf:type", _term("owl:ObjectProperty"))
        node.say("rdfs:range", address.of("kind", relation.range_class))
    else:  # it may point at a thing or a value, which neither kind of OWL property may
        node.say("rdf:type", _term("rdf:Property"))
    if relation.symmetric:
        node.say("rdf:type", _term("owl:SymmetricProperty"))
    if relation.transitive:
        node.say("rdf:type", _term("owl:TransitiveProperty"))
    if relation.asymmetric:
        node.say("rdf:type", _term("owl:AsymmetricProperty"))
    if relation.irreflexive:
        node.say("rdf:type", _term("owl:IrreflexiveProperty"))
    node.say("rdfs:label", relation.label)
    node.say("scf:key", relation.key)
    if relation.domain_class is not None:
        node.say("rdfs:domain", address.of("kind", relation.domain_class))
    if relation.sub_property_of is not None:
        node.say("rdfs:subPropertyOf", address.of("relation", relation.sub_property_of))
    if relation.inverse_of is not None:
        node.say("owl:inverseOf", address.of("relation", relation.inverse_of))
    # OWL's functional has no time: one value ever, not one at a time.
    node.say("scf:oneValueAtATime", _TRUE if relation.functional else None)
    node.say("scf:oneThingAtATime", _TRUE if relation.inverse_functional else None)
    node.say("scf:relationKind", relation.kind.value)
    return node


def export_facts(
    service: WorldModelService,
    workspace_id: uuid.UUID,
    *,
    format: ExportFormat,
    counts: Counts,
    at: datetime,
    as_of: datetime,
) -> Iterator[str]:
    """Every thing and every fact recorded by ``as_of``, withdrawn ones too, as they stood at
    ``at``. What was removed for good is left out.

    For one moment in one file, ``service``'s session is in one repeatable-read transaction.
    """
    # Kinds and relations have no history: these are today's, whatever ``as_of`` is.
    address = _Addresses(
        workspace_id, service.list_classes(workspace_id), service.list_relations(workspace_id)
    )
    return _written(
        _fact_nodes(service, workspace_id, address, counts, at=at, as_of=as_of), counts, format
    )


def _fact_nodes(
    service: WorldModelService,
    workspace_id: uuid.UUID,
    address: _Addresses,
    counts: Counts,
    *,
    at: datetime,
    as_of: datetime,
) -> Iterator[Node]:
    merges = service._merge_map(workspace_id, as_of=as_of)
    after: uuid.UUID | None = None
    while things := service.repository.entity_page(
        workspace_id, as_of=as_of, after=after, limit=PAGE
    ):
        after = things[-1].id
        for thing in things:
            counts.things += 1
            yield _thing_node(thing, address, merges)

    disputed = service.disputed_facts(workspace_id, at=at, as_of=as_of)
    after = None
    while facts := service.repository.fact_page(workspace_id, as_of=as_of, after=after, limit=PAGE):
        after = facts[-1].id
        ids = [fact.id for fact in facts]
        evidence = service.repository.evidence_for(workspace_id, ids, as_of=as_of)
        whys = service.why(workspace_id, facts)
        for fact in service._merged_view(workspace_id, facts, as_of=as_of):
            counts.facts += 1
            yield from _fact_node(
                fact,
                address,
                evidence.get(fact.id, []),
                whys.get(fact.id),
                disputed=fact.id in disputed,
                at=at,
            )


def _thing_node(
    thing: EntityData, address: _Addresses, merges: Mapping[uuid.UUID, uuid.UUID]
) -> Node:
    node = Node(address.of("thing", thing.id))
    node.say("rdf:type", _term("scf:Thing"))
    if thing.label != REMOVED_TEXT:
        node.say("rdfs:label", thing.label)
    if thing.type_key is not None:
        node.say("rdf:type", address.of("kind", thing.type_key))
    if thing.id in merges:
        became = WorldModelService._resolve_id(thing.id, merges)
        node.say("owl:sameAs", address.of("thing", became))
    return node


def _fact_node(
    fact: FactData,
    address: _Addresses,
    evidence: list[EvidenceData],
    why: Why | None,
    *,
    disputed: bool,
    at: datetime,
) -> Iterator[Node]:
    subject = address.of("thing", fact.subject_id)
    predicate = address.predicate(fact)
    target: Value = (
        address.of("thing", fact.object_id)
        if fact.object_id is not None
        else Literal(fact.value or "")
    )
    state = _fact_state(fact, at)
    derived = fact.layer is Layer.DERIVED

    node = Node(address.of("fact", fact.id))
    node.say("rdf:type", _term("rdf:Statement"), _term("prov:Entity"))
    node.say("rdf:subject", subject)
    node.say("rdf:predicate", predicate)
    node.say("rdf:object", target)
    node.say("scf:phrase", fact.phrase)
    node.say("scf:state", state)
    node.say("scf:mood", fact.mood.value if fact.mood is not None else None)
    node.say("scf:disputed", _TRUE if disputed else None)
    node.say("scf:workedOut", _TRUE if derived else None)
    node.say("scf:layer", fact.layer.value)
    node.say("scf:confidence", Literal(repr(float(fact.confidence)), "xsd:double"))
    if fact.qualifiers:
        node.say("scf:qualifiers", json.dumps(dict(fact.qualifiers), ensure_ascii=False))
    if fact.valid_from is not None:
        node.say("scf:validFrom", _time(fact.valid_from))
        node.say("scf:validFromPrecision", fact.valid_from_precision.value)
    if fact.valid_to is not None:
        # The first moment it no longer holds: "until 2024" is the start of 2025.
        node.say("scf:validUntil", _time(fact.valid_to))
        node.say("scf:validUntilPrecision", fact.valid_to_precision.value)
    node.say("prov:generatedAtTime", _time(fact.recorded_at))
    if fact.invalidated_at is not None:
        node.say("prov:invalidatedAtTime", _time(fact.invalidated_at))
        reason = fact.invalidated_reason
        node.say("scf:withdrawnBecause", reason.value if reason is not None else None)
    node.say("scf:sourceKind", fact.source_kind.value)
    node.say("scf:recordedBy", fact.actor)
    if fact.supersedes_id is not None:
        node.say("prov:wasRevisionOf", address.of("fact", fact.supersedes_id))
    if why is not None:
        node.say("scf:rule", why.rule)
        node.say("prov:wasDerivedFrom", *(address.of("fact", p.id) for p in why.premises))
    quotes = [row for row in evidence if row.quote not in (REMOVED_TEXT, ALSO_ENTERED)]
    node.say("prov:hadPrimarySource", *(address.of("quote", row.id) for row in quotes))
    yield node

    for row in quotes:
        quoted = Node(address.of("quote", row.id))
        quoted.say("rdf:type", _term("prov:Entity"))
        quoted.say("prov:value", row.quote)
        quoted.say("scf:source", row.source_ref)
        quoted.say("scf:documentTime", _time(row.doc_time) if row.doc_time is not None else None)
        yield quoted

    if state == "current" and not disputed and not derived:
        plain = Node(subject)
        plain.say(predicate, target)
        yield plain


__all__ = ["PAGE", "Counts", "ExportFormat", "export_facts", "export_vocabulary"]
