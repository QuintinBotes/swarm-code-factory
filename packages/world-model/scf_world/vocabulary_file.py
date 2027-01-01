"""Reads a vocabulary file: Turtle, RDF/XML or JSON-LD, into plain data (#787).

A person's file is read in the file reader's own process, and never in the API; the packs in
``packs/`` are SCF's own. Nothing a file names is fetched.
What SCF has no place for is counted, not dropped in silence.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from io import BytesIO
from itertools import combinations
from typing import Any, Literal, NoReturn
from xml.sax import SAXParseException

import rdflib.parser
import rdflib.plugins.parsers.jsonld
import rdflib.plugins.shared.jsonld.context
import rdflib.plugins.shared.jsonld.util
from pydantic import BaseModel, Field
from rdflib import BNode, Graph, URIRef
from rdflib import Literal as Text
from rdflib.namespace import DC, DCTERMS, OWL, RDF, RDFS, SKOS, XSD
from rdflib.parser import InputSource
from rdflib.plugins.stores.memory import Memory
from rdflib.term import Node

from scf_world.ledger import KEY_RE, SYSTEM_RELATIONS, RelationKind, WorldValidationError
from scf_world.vocabulary import VALUE

__all__ = [
    "MAX_BYTES",
    "MAX_ENTRIES",
    "MAX_TRIPLES",
    "FileFormat",
    "FileKind",
    "FileRelation",
    "Unused",
    "VocabularyFile",
    "read_vocabulary",
]

FileFormat = Literal["turtle", "xml", "json-ld"]

MAX_BYTES = 5 * 1024 * 1024
MAX_TRIPLES = 100_000
#: Each is looked for in the whole file. An editor writes one for each address it uses.
MAX_ENTITIES = 1_000
_XML_ENCODINGS = (b"utf-8", b"us-ascii", b"iso-8859-1")
MAX_ENTRIES = 5_000
#: The most kinds in one "all of these exclude each other": they are kept as pairs.
_MAX_EXCLUSIVE = 100
#: What the tables hold.
_MAX_LABEL, _MAX_ADDRESS, _MAX_KEY = 255, 512, 40

_SCF = "urn:scf:vocab:"
#: Every kind is one of these, and they say nothing.
_ANYTHING = {OWL.Thing, RDFS.Resource, OWL.topObjectProperty, OWL.topDataProperty}
_CLASSES = (OWL.Class, RDFS.Class)
_RELATIONS = (RDF.Property, OWL.ObjectProperty, OWL.DatatypeProperty)
#: What the type of a relation says about it.
_RULES = {
    OWL.FunctionalProperty: "functional",
    OWL.InverseFunctionalProperty: "inverse_functional",
    OWL.SymmetricProperty: "symmetric",
    OWL.TransitiveProperty: "transitive",
    OWL.AsymmetricProperty: "asymmetric",
    OWL.IrreflexiveProperty: "irreflexive",
}
_LISTS = {OWL.unionOf, OWL.intersectionOf, OWL.complementOf, OWL.oneOf}
#: A notice, for the key ends up another.
_VALUE_KEY = "the key 'value' for a kind: SCF keeps it for plain values"
_LICENCES = (DCTERMS.license, DC.rights, DCTERMS.rights)


class FileKind(BaseModel):
    """A kind of thing; others are named by their address."""

    address: str
    #: The key SCF itself wrote, or one made from the address.
    key: str
    label: str
    parents: list[str] = Field(default_factory=list)
    disjoint: list[str] = Field(default_factory=list)


class FileRelation(BaseModel):
    address: str
    key: str
    label: str
    kind: RelationKind = RelationKind.STATE
    #: The address of the kind at its start.
    domain: str | None = None
    #: The address of the kind at its other end, unless that is a plain value.
    range: str | None = None
    takes_value: bool = False
    functional: bool = False
    inverse_functional: bool = False
    transitive: bool = False
    symmetric: bool = False
    asymmetric: bool = False
    irreflexive: bool = False
    inverse_of: str | None = None
    sub_property_of: str | None = None


class Unused(BaseModel):
    """Something in the file that SCF has no place for, and how often it is there."""

    what: str
    count: int


class VocabularyFile(BaseModel):
    """What a file says, as far as SCF can hold it."""

    name: str | None = None
    source: str | None = None
    licence: str | None = None
    kinds: list[FileKind]
    relations: list[FileRelation]
    unused: list[Unused]
    #: Other files it builds on (``owl:imports``). They are named, and never fetched.
    imports: list[str]


class _TooLargeError(Exception):
    pass


def _refuse_address(*args: Any, **kwargs: Any) -> NoReturn:
    raise WorldValidationError("the file needs something at an address, and SCF fetches nothing")


# rdflib opens an address in these three places, a path on this machine included. The checks
# below name what is wrong; this holds for what they miss, for every use in this process.
setattr(rdflib.parser, "_urlopen", _refuse_address)  # noqa: B010
setattr(rdflib.parser, "_create_input_source_from_location", _refuse_address)  # noqa: B010
setattr(rdflib.plugins.shared.jsonld.context, "source_to_json", _refuse_address)  # noqa: B010

# rdflib prefers orjson when it is installed. Python's own reader is the one the checks below
# use, so both see the same file.
setattr(rdflib.plugins.shared.jsonld.util, "_HAS_ORJSON", False)  # noqa: B010
setattr(rdflib.plugins.parsers.jsonld, "_HAS_ORJSON", False)  # noqa: B010

#: What the database can't keep as text.
_UNKEEPABLE = re.compile("[\0\ud800-\udfff]")


class _Limited(Memory):
    """rdflib's memory store, which stops a file that expands while it is read, or that
    says something the database can't keep."""

    count = 0

    def add(self, triple: Any, *args: Any, **kwargs: Any) -> None:
        self.count += 1
        if any(_UNKEEPABLE.search(term) for term in triple):
            raise WorldValidationError("the file has a character that isn't text")
        if self.count > MAX_TRIPLES:
            raise _TooLargeError
        super().add(triple, *args, **kwargs)


def read_vocabulary(data: bytes, format: FileFormat) -> VocabularyFile:
    """The kinds and relations in ``data``; ``WorldValidationError`` when it can't be read."""
    if len(data) > MAX_BYTES:
        raise WorldValidationError("the file is larger than 5 MB")
    graph = Graph(store=_Limited())
    source = InputSource("urn:scf:file")
    source.setByteStream(BytesIO(data))
    source.setEncoding("utf-8")
    try:
        if format == "json-ld":
            _refuse_outside_context(json.loads(data))
        elif format == "xml":
            _refuse_expansion(data)
        graph.parse(source, format=format)
    except WorldValidationError:
        raise
    except _TooLargeError:
        raise WorldValidationError(
            f"the file says more than {MAX_TRIPLES:,} things (triples)"
        ) from None
    except RecursionError:
        raise WorldValidationError("the file is nested too deep to read") from None
    except Exception as exc:  # rdflib raises whatever its parsers do
        raise WorldValidationError(f"the file can't be read as {format}{_where(exc)}") from exc
    return _Reader(graph).read()


def _where(exc: Exception) -> str:
    """The line a parser stopped at, when it says one. Its own words quote the file."""
    if isinstance(exc, SAXParseException):
        line = exc.getLineNumber()
    elif isinstance(exc, json.JSONDecodeError):
        line = exc.lineno
    else:
        lines = getattr(exc, "lines", None)  # rdflib's BadSyntax, counted from 0
        line = lines + 1 if isinstance(lines, int) else None
    return f": something is wrong at line {line}" if line else ""


def _refuse_expansion(data: bytes) -> None:
    """XML can name a text and repeat it. An editor's short prefixes are fine; a name inside
    a name, or a file that is many times its size once written out, is refused."""
    # What is looked for below is only found in an encoding that writes ASCII as it is.
    named = re.search(rb"""<\?xml[^>]*?encoding\s*=\s*["']([^"']*)""", data)
    if b"\0" in data or (named and named[1].lower() not in _XML_ENCODINGS):
        raise WorldValidationError("the file is not in UTF-8: save it as that first")
    if re.search(rb"<!ENTITY\s+%", data):
        raise WorldValidationError("the file declares parameter entities, which SCF doesn't read")
    if data.count(b"<!ENTITY") > MAX_ENTITIES:
        raise WorldValidationError(f"the file declares more than {MAX_ENTITIES:,} entities")
    size = len(data)
    for name, text in re.findall(rb"""<!ENTITY\s+([^\s"'>]+)\s+("[^"]*"|'[^']*')""", data):
        if b"&" in text:
            raise WorldValidationError("the file has entities inside entities")
        size += len(text) * data.count(b"&" + name + b";")
    if size > 2 * MAX_BYTES:
        raise WorldValidationError("the file is far larger once it is written out")


def _refuse_outside_context(value: Any) -> None:
    """JSON-LD can keep the meaning of its words at an address. SCF fetches none."""
    left = [value]
    while left:
        current = left.pop()
        if isinstance(current, dict):
            contexts = [current.get("@context")]
            while contexts:
                context = contexts.pop()
                if isinstance(context, list):
                    contexts.extend(context)
                elif isinstance(context, str):
                    raise WorldValidationError(
                        f"the file needs {context[:200]!r} to be understood, and SCF fetches "
                        "nothing. Save it with its context inside, or as Turtle"
                    )
            if "@import" in current:
                raise WorldValidationError("the file imports a context, and SCF fetches nothing")
            left.extend(current.values())
        elif isinstance(current, list):
            left.extend(current)


def _short(address: Node) -> str:
    """``owl:Restriction`` for a well-known address."""
    for prefix, space in (("owl", OWL), ("rdfs", RDFS), ("rdf", RDF), ("skos", SKOS)):
        if str(address).startswith(str(space)):
            return f"{prefix}:{str(address)[len(str(space)) :]}"
    return str(address)[:200]


def _key_from(*names: str) -> str:
    """A key from the first name that gives one: ``worksFor`` is ``works_for``."""
    for name in names:
        plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
        words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", plain)
        key = re.sub(r"[^a-z0-9]+", "_", words.lower()).strip("_")[:_MAX_KEY].strip("_")
        if key:
            return key
    return "entry"


class _Reader:
    def __init__(self, graph: Graph) -> None:
        self._graph = graph
        self._unused: Counter[str] = Counter()
        kinds = {node for type_ in _CLASSES for node in graph.subjects(RDF.type, type_)}
        kinds |= set(graph.subjects(RDFS.subClassOf))
        relations = {node for type_ in _RELATIONS for node in graph.subjects(RDF.type, type_)}
        relations |= {node for rule in _RULES for node in graph.subjects(RDF.type, rule)}
        relations |= set(graph.subjects(RDFS.subPropertyOf))
        relations -= set(graph.subjects(RDF.type, OWL.AnnotationProperty))
        self._kinds = self._named(kinds)
        self._relations = self._named(relations - kinds)

    def _named(self, nodes: Iterable[Node]) -> list[URIRef]:
        return sorted(
            node
            for node in nodes
            if isinstance(node, URIRef) and node not in _ANYTHING and len(node) <= _MAX_ADDRESS
        )

    def read(self) -> VocabularyFile:
        if len(self._kinds) + len(self._relations) > MAX_ENTRIES:
            raise WorldValidationError(
                f"the file has more than {MAX_ENTRIES:,} kinds and relations"
            )
        keys = (
            self._keys(self._kinds, taken={VALUE}),
            self._keys(self._relations, taken=set(SYSTEM_RELATIONS)),
        )
        exclusive = self._exclusive()
        kinds = [self._kind(node, keys[0][node], exclusive) for node in self._kinds]
        relations = [
            self._relation(node, keys[1][node])
            for node in self._relations
            if keys[1][node] not in SYSTEM_RELATIONS  # SCF's own, and every workspace has it
        ]
        if not kinds and not relations:
            raise WorldValidationError("the file has no kinds or relations")
        self._count_rest()
        unused = sorted(self._unused.items(), key=lambda item: (-item[1], item[0]))
        imports = sorted(
            str(node)[:_MAX_ADDRESS] for node in self._graph.objects(None, OWL.imports)
        )
        header = next(iter(self._graph.subjects(RDF.type, OWL.Ontology)), None)
        return VocabularyFile(
            name=self._text(header, DCTERMS.title, DC.title, RDFS.label),
            source=self._text(header, DCTERMS.source, DC.source)
            or (str(header)[:_MAX_ADDRESS] if isinstance(header, URIRef) else None),
            licence=self._text(header, *_LICENCES),
            kinds=kinds,
            relations=relations,
            unused=[Unused(what=what, count=n) for what, n in unused[:100]],
            imports=imports[:100],
        )

    # --- names --------------------------------------------------------------- #

    def _keys(self, nodes: list[URIRef], taken: Iterable[str] = ()) -> dict[URIRef, str]:
        """A key for each: the one SCF wrote, or else one made from the address."""
        keys: dict[URIRef, str] = {}
        reserved = frozenset(taken)
        used = set(taken)
        for node in nodes:
            written = str(self._graph.value(node, URIRef(f"{_SCF}key"), any=True) or "")
            own = (
                written in SYSTEM_RELATIONS
                and node.startswith("urn:scf:")
                and node.endswith(f":relation:{written}")
            )
            if KEY_RE.fullmatch(written) and (written not in used or own):
                keys[node] = written
                used.add(written)
        for node in nodes:
            if node in keys:
                continue
            base = _key_from(re.split(r"[#/:]", node.rstrip("#/:"))[-1], self._label(node) or "")
            if base == VALUE and VALUE in reserved:
                self._unused[_VALUE_KEY] += 1
            key, number = base, 2
            while key in used:
                end = f"_{number}"
                key, number = base[: _MAX_KEY - len(end)] + end, number + 1
            keys[node] = key
            used.add(key)
        return keys

    def _label(self, node: Node) -> str | None:
        """Its name: in English, else without a language, else the first there is."""
        labels = [
            label
            for predicate in (RDFS.label, SKOS.prefLabel)
            for label in self._graph.objects(node, predicate)
            if isinstance(label, Text) and str(label).strip()
        ]

        def order(label: Text) -> tuple[int, str, str]:
            language = (label.language or "").lower()
            english = 0 if language.split("-")[0] == "en" else 1 if not language else 2
            return english, language, str(label)

        if not labels:
            return None
        text = str(min(labels, key=order))
        # A file's own line breaks go; what SCF wrote comes back as it was.
        own = str(node).startswith("urn:scf:")
        return (text if own else " ".join(text.split()))[:_MAX_LABEL]

    def _text(self, node: Node | None, *predicates: URIRef) -> str | None:
        if node is None:
            return None
        for predicate in predicates:
            for value in sorted(self._graph.objects(node, predicate), key=str):
                if text := " ".join(str(value).split()):
                    return text[:_MAX_LABEL]
        return None

    # --- entries ------------------------------------------------------------- #

    def _refer(self, node: Node, predicate: URIRef) -> list[str]:
        """The addresses ``node`` points at: the workspace may know one that the file doesn't."""
        found = []
        for target in sorted(self._graph.objects(node, predicate), key=str):
            if target in _ANYTHING or target == node:
                continue
            if isinstance(target, URIRef) and len(target) <= _MAX_ADDRESS:
                found.append(str(target))
            elif isinstance(target, URIRef):
                self._unused["an address that is too long"] += 1
            # A blank node is a restriction or a union, counted where it is described.
        return found

    def _one(self, node: Node, predicate: URIRef) -> str | None:
        found = self._refer(node, predicate)
        if len(found) > 1:  # OWL means all of them at once, which SCF can't say
            self._unused[f"more than one {_short(predicate)}"] += 1
            return None
        return found[0] if found else None

    def _exclusive(self) -> dict[str, set[str]]:
        """The kinds that exclude each other, by the first of the two."""
        pairs: dict[str, set[str]] = {}
        for node in self._kinds:
            pairs[str(node)] = set(self._refer(node, OWL.disjointWith))
        for group in self._graph.subjects(RDF.type, OWL.AllDisjointClasses):
            head = self._graph.value(group, OWL.members)
            try:
                members = sorted(self._named(self._graph.items(head)) if head is not None else [])
            except ValueError as exc:  # a list that comes back to itself
                raise WorldValidationError("the file has a list without an end") from exc
            if len(members) > _MAX_EXCLUSIVE:
                self._unused["a group of more than 100 kinds that exclude each other"] += 1
                continue
            for one, other in combinations(map(str, members), 2):
                if one in pairs:
                    pairs[one].add(other)
                elif other in pairs:
                    pairs[other].add(one)
        return pairs

    def _kind(self, node: URIRef, key: str, exclusive: dict[str, set[str]]) -> FileKind:
        return FileKind(
            address=str(node),
            key=key,
            label=self._label(node) or key.replace("_", " "),
            parents=self._refer(node, RDFS.subClassOf),
            disjoint=sorted(exclusive.get(str(node), ())),
        )

    def _relation(self, node: URIRef, key: str) -> FileRelation:
        graph = self._graph
        types = set(graph.objects(node, RDF.type))
        said = {rule: True for type_, rule in _RULES.items() if type_ in types}
        if {"symmetric", "asymmetric"} <= said.keys():
            raise WorldValidationError(f"{node} can't always and never be both ways")
        for name, rule in (
            ("oneValueAtATime", "functional"),
            ("oneThingAtATime", "inverse_functional"),
        ):
            if graph.value(node, URIRef(_SCF + name), any=True) is not None:
                said[rule] = True
        written = graph.value(node, URIRef(f"{_SCF}relationKind"), any=True)
        ends = self._refer(node, RDFS.range)
        values = {end for end in ends if URIRef(end) in (RDFS.Literal, RDF.langString)}
        values |= {end for end in ends if end.startswith(str(XSD))}
        value = OWL.DatatypeProperty in types or bool(ends and values == set(ends))
        return FileRelation(
            address=str(node),
            key=key,
            label=self._label(node) or key.replace("_", " "),
            kind=RelationKind(str(written))
            if written is not None and str(written) in set(RelationKind)
            else RelationKind.STATE,
            domain=self._one(node, RDFS.domain),
            range=None if value else self._one(node, RDFS.range),
            takes_value=value,
            inverse_of=self._one(node, OWL.inverseOf),
            sub_property_of=self._one(node, RDFS.subPropertyOf),
            **said,
        )

    # --- what is left -------------------------------------------------------- #

    def _count_rest(self) -> None:
        """Count what the file says that no kind or relation holds."""
        entries = {*self._kinds, *self._relations}
        headers = {
            *self._graph.subjects(RDF.type, OWL.Ontology),
            *self._graph.subjects(RDF.type, OWL.AllDisjointClasses),
        }
        notes = set(self._graph.subjects(RDF.type, OWL.AnnotationProperty)) - entries
        used = {
            RDFS.label,
            SKOS.prefLabel,
            RDFS.subClassOf,
            RDFS.subPropertyOf,
            RDFS.domain,
            RDFS.range,
            OWL.disjointWith,
            OWL.inverseOf,
            RDFS.isDefinedBy,
        }
        types = {*_CLASSES, *_RELATIONS, *_RULES}
        for subject, predicate, value in self._graph:
            if subject in headers or str(predicate).startswith(_SCF):
                continue
            if subject in notes:
                self._unused["owl:AnnotationProperty"] += value == OWL.AnnotationProperty
                continue
            if isinstance(subject, BNode):
                if predicate == RDF.type and value not in types:
                    self._unused[_short(value)] += 1
                elif predicate in _LISTS:
                    self._unused[_short(predicate)] += 1
            elif subject not in entries:
                if subject not in _ANYTHING:
                    self._unused["facts about things, which an import of a vocabulary leaves"] += 1
            elif predicate == RDF.type:
                if value not in types:
                    self._unused[_short(value)] += 1
            elif predicate not in used:
                self._unused[_short(predicate)] += 1
