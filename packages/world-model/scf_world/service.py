"""World-model orchestration: transactions over the pure modules + SQL.

``WorldModelService`` is the only place domain rules meet persistence: it
resolves names to entities (recall channel 1), asserts/supersedes/retracts
facts, runs temporal closing and reasoning, drives extraction through the
workspace ``ModelClient`` (refusing when none is configured — never a fake),
and runs the proposal lifecycle with its shadow gate. Methods flush but
never commit; the caller (HTTP router) owns the transaction, so a mutation
and its audit event commit atomically.
"""

from __future__ import annotations

import contextlib
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import batched, pairwise, product
from typing import Any, Literal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scf_contracts import ModelClient, ModelRequest, ModelResponse
from scf_contracts.redaction import redact_secrets
from scf_db.models.world import REMOVED_TEXT, WorldDocument, WorldPhraseLink, WorldTableLink
from scf_world import auto_accept, duplicates, linking, rules, table_links
from scf_world.conflicts import Conflict, functional_conflicts, structural_conflicts
from scf_world.decisions import DriftReport, FactChange, drift, says_otherwise
from scf_world.documents import (
    VERSIONS_KEPT,
    content_hash,
    document_date_columns,
    is_stated,
    latest_version,
    prune_versions,
)
from scf_world.extraction import DropReason, VerifiedStatement
from scf_world.governance import Precedent, by_policy
from scf_world.identity import (
    ancestors,
    classes_disjoint,
    names_match,
    normalise_name,
    other_names,
    types_compatible,
)
from scf_world.ledger import (
    ALSO_ENTERED,
    KNOWN_AS_KEY,
    KNOWN_AS_RELATION,
    SYSTEM_RELATIONS,
    ClassDef,
    ConflictError,
    DecisionData,
    EntityData,
    EvidenceData,
    FactData,
    FeedbackData,
    FeedbackOutcome,
    ForbiddenError,
    InvalidatedReason,
    Layer,
    MergeData,
    ModelNotConfiguredError,
    Mood,
    NotFoundError,
    ProposalData,
    ProposalStatus,
    RelationDef,
    RelationKind,
    RemovedError,
    SourceKind,
    Statement,
    WorldValidationError,
    dedup_key,
    effective_confidence,
    known_by,
    normalise_phrase,
    normalise_value,
    validate_key,
)
from scf_world.links import IS_A
from scf_world.reading import (
    INGEST_BATCH_CHARS,
    Reading,
    find_document_date,
    given_document_date,
    read_pages,
    split_pages,
)
from scf_world.reasoning import DerivedFact, Violation
from scf_world.reasoning import derive as _derive_pure
from scf_world.repository import Link, WorldRepository
from scf_world.temporal import Closure, compute_ends
from scf_world.time import WorldBound, bound_text, ensure_utc, holds_at, parse_bound, period_end
from scf_world.values import ValueType, canonical_unit
from scf_world.vocabulary import VocabularyProblem, check_vocabulary

Clock = Callable[[], datetime]

#: The most steps between two things a path search looks for.
MAX_PATH_STEPS = 4
#: A path search reads no more facts than this, and takes no longer.
MAX_PATH_FACTS = 20_000
MAX_PATH_SECONDS = 5.0
#: Things looked up in one query of a path search, so that none of them takes long.
_PATH_BATCH = 500
#: Facts shown for one step of a path.
_STEP_FACTS = 5

#: How far a merge chain is followed when resolving an id to its survivor.
_MAX_MERGE_HOPS = 8

#: Longest document one ingest accepts (#526). Ingest runs inside the request,
#: so this bounds it to a handful of model calls.
# shortcut: ingest is synchronous and reports no progress, because the API only
# has fire-and-forget worker tasks (no job record to report progress through);
# move it to a worker job with a progress row when longer documents are needed.
MAX_INGEST_CHARS = 50_000


#: What the file reader puts after a word of a scan it is unsure of (``scf_reader.marks``).
UNSURE = "[?]"


def _given(*values: object) -> list[str]:
    return [str(value) for value in values if value is not None]


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class StatementInput:
    """A claim as a caller states it (entities by id or by name)."""

    phrase: str
    subject_id: uuid.UUID | None = None
    subject_name: str | None = None
    subject_type: str | None = None
    predicate_key: str | None = None
    object_id: uuid.UUID | None = None
    object_name: str | None = None
    object_type: str | None = None
    value: str | None = None
    layer: Layer | None = None
    mood: Mood | None = None
    qualifiers: Mapping[str, Any] = field(default_factory=dict)
    confidence: float = 1.0
    valid_from_text: str | None = None
    valid_to_text: str | None = None

    def identity(self) -> str:
        """Normalised comparable identity (governance precedents)."""
        subject = (
            str(self.subject_id)
            if self.subject_id is not None
            else normalise_name(self.subject_name or "")
        )
        if self.object_id is not None:
            target = str(self.object_id)
        elif self.object_name is not None:
            target = normalise_name(self.object_name)
        else:
            target = normalise_value(self.value or "")
        return "|".join(
            (
                subject,
                self.predicate_key or normalise_phrase(self.phrase),
                target,
                (self.valid_from_text or "").strip(),
                (self.valid_to_text or "").strip(),
            )
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "phrase": self.phrase,
            "subject_id": str(self.subject_id) if self.subject_id else None,
            "subject_name": self.subject_name,
            "subject_type": self.subject_type,
            "predicate_key": self.predicate_key,
            "object_id": str(self.object_id) if self.object_id else None,
            "object_name": self.object_name,
            "object_type": self.object_type,
            "value": self.value,
            "layer": self.layer.value if self.layer else None,
            "mood": self.mood.value if self.mood else None,
            "qualifiers": dict(self.qualifiers),
            "confidence": self.confidence,
            "valid_from": self.valid_from_text,
            "valid_to": self.valid_to_text,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> StatementInput:
        def _uuid(key: str) -> uuid.UUID | None:
            raw = payload.get(key)
            return uuid.UUID(str(raw)) if raw else None

        layer = payload.get("layer")
        mood = payload.get("mood")
        return cls(
            phrase=str(payload.get("phrase") or ""),
            subject_id=_uuid("subject_id"),
            subject_name=payload.get("subject_name"),
            subject_type=payload.get("subject_type"),
            predicate_key=payload.get("predicate_key"),
            object_id=_uuid("object_id"),
            object_name=payload.get("object_name"),
            object_type=payload.get("object_type"),
            value=payload.get("value"),
            layer=Layer(str(layer)) if layer else None,
            mood=Mood(str(mood)) if mood else None,
            qualifiers=dict(payload.get("qualifiers") or {}),
            confidence=float(payload.get("confidence") or 1.0),
            valid_from_text=payload.get("valid_from"),
            valid_to_text=payload.get("valid_to"),
        )


@dataclass(frozen=True)
class AssertResult:
    fact: FactData
    created: bool
    created_entity_ids: tuple[uuid.UUID, ...] = ()
    typed_entity_ids: tuple[uuid.UUID, ...] = ()


@dataclass(frozen=True)
class IngestResult:
    chunks: int
    facts_created: int
    duplicates: int
    entities_created: int
    drops: int
    drops_by_reason: dict[str, int]
    fact_ids: tuple[uuid.UUID, ...]
    document_id: uuid.UUID
    #: Facts that were only in the version before this one.
    facts_withdrawn: int = 0
    #: The fact of each statement read, in order, and whether it is new; ``None`` for one
    #: that was removed for good.
    stored: tuple[tuple[uuid.UUID | None, bool], ...] = ()


@dataclass(frozen=True)
class DeriveResult:
    created: int
    invalidated: int
    capped: tuple[str, ...]
    violations: tuple[Violation, ...]


@dataclass(frozen=True)
class EntityProfile:
    entity: EntityData
    resolved_id: uuid.UUID
    names: tuple[str, ...]
    facts: tuple[FactData, ...]
    object_of: tuple[FactData, ...]
    #: What each other thing named in the facts is, by the id the fact gives. A merged
    #: thing is given as the one it became.
    neighbours: Mapping[uuid.UUID, EntityData]
    #: Facts about it, at either end, that SCF knows to hold only from a day after ``at``.
    unknown: tuple[FactData, ...] = ()


@dataclass(frozen=True)
class EntityHit:
    """A thing found, with all its names and how many facts it is part of."""

    entity: EntityData
    names: tuple[str, ...]
    fact_count: int


@dataclass(frozen=True)
class PathStep:
    """From one thing to the next, by the facts between them (in either direction)."""

    from_id: uuid.UUID
    to_id: uuid.UUID
    links: tuple[Link, ...]


@dataclass(frozen=True)
class PathResult:
    """The shortest paths found. A ``limit_hit`` means there may be others, even shorter ones."""

    paths: tuple[tuple[PathStep, ...], ...]
    entities: Mapping[uuid.UUID, EntityData]
    limit_hit: Literal["facts", "time", "paths"] | None


@dataclass(frozen=True)
class ChangeEvent:
    """A fact recorded or invalidated, with what was said before and after."""

    kind: Literal["asserted", "invalidated"]
    fact: FactData
    occurred_at: datetime
    old: FactData | None
    new: FactData | None
    reason: str | None = None


@dataclass(frozen=True)
class Why:
    """How a fact was worked out."""

    rule: str
    premises: tuple[FactData, ...]


def _derived_key(statement: Statement) -> tuple[str, datetime | None]:
    """What tells one worked-out fact from another: one known true from another day is new."""
    return dedup_key(statement), statement.known_on.instant


def _fact_state(fact: FactData, now: datetime) -> str:
    """Whether a fact still stands; if so its mood, or else where now is in its dates."""
    if fact.invalidated_at is not None:
        replaced = fact.invalidated_reason is InvalidatedReason.SUPERSEDED
        return "replaced" if replaced else "withdrawn"
    if fact.mood is not None:
        return fact.mood.value
    if holds_at(fact, now):
        return "current"
    since = fact.valid_from or fact.known_on
    return "upcoming" if since is not None and since > now else "ended"


@dataclass(frozen=True)
class ProposalDecisionOutcome:
    proposal: ProposalData
    fact: FactData | None
    result: AssertResult | None = None
    #: What accepting a ``link`` gave.
    link: WorldPhraseLink | WorldTableLink | None = None


@dataclass(frozen=True)
class VocabularyChange[D: ClassDef | RelationDef]:
    """A vocabulary entry before and after."""

    old: D
    new: D


@dataclass(frozen=True)
class VocabularyRemoval:
    """A removed vocabulary entry and what another took over from it."""

    old: ClassDef | RelationDef
    replaced_by: str | None = None
    #: The things of a removed class, or the facts of a removed relation.
    moved: int = 0
    #: The entries that named the removed one.
    changes: tuple[VocabularyChange[ClassDef | RelationDef], ...] = ()


def _check_class(definition: ClassDef, classes: Mapping[str, ClassDef]) -> None:
    """Refuse a class that names unknown classes or would be its own ancestor."""
    key = definition.key
    for parent in definition.parent_keys:
        validate_key(parent, what="parent key")
        if parent == key:
            raise WorldValidationError(f"class {key!r} lists itself as parent")
        if parent not in classes:
            raise WorldValidationError(f"unknown parent class {parent!r}")
        if key in ancestors(parent, classes):
            raise WorldValidationError(f"class {key!r} is already above {parent!r}: a loop")
    for other in definition.disjoint_with:
        validate_key(other, what="disjoint class key")
        if other != key and other not in classes:
            raise WorldValidationError(f"unknown disjoint class {other!r}")


def _with_values(definition: RelationDef) -> RelationDef:
    """``definition`` with the type of its values written one way, or refused."""
    kind = definition.value_type
    unit = canonical_unit(definition.value_unit or "") or None
    choices = tuple(" ".join(choice.split()) for choice in definition.value_choices)
    if kind is not ValueType.TEXT and (
        definition.key == KNOWN_AS_KEY or definition.range_class not in (None, "value")
    ):
        raise WorldValidationError("only a relation to a value can say what type it is")
    if unit is not None and kind is not ValueType.AMOUNT:
        raise WorldValidationError("only an amount has a unit")
    if bool(choices) != (kind is ValueType.CHOICE):
        raise WorldValidationError("a list of choices goes with the type 'choice', and only there")
    if not all(choices) or len({choice.casefold() for choice in choices}) != len(choices):
        raise WorldValidationError("each choice needs its own words")
    return replace(definition, value_unit=unit, value_choices=choices)


def _check_relation(
    definition: RelationDef, relations: Mapping[str, RelationDef], classes: Mapping[str, ClassDef]
) -> None:
    """Refuse a relation that names unknown entries or would be a kind of itself."""
    if definition.domain_class is not None and definition.domain_class not in classes:
        raise WorldValidationError(f"unknown domain class {definition.domain_class!r}")
    if definition.range_class not in (None, "value") and definition.range_class not in classes:
        raise WorldValidationError(f"unknown range class {definition.range_class!r}")
    if definition.asymmetric and definition.symmetric:
        raise WorldValidationError("a relation can't always and never be both ways")
    inverse_of, general = definition.inverse_of, definition.sub_property_of
    for ref, what in ((inverse_of, "inverse_of"), (general, "sub_property_of")):
        if ref is not None and ref != KNOWN_AS_KEY:
            validate_key(ref, what=f"{what} key")
            if ref not in relations:
                raise WorldValidationError(f"unknown relation key {ref!r} for {what}")
    seen: set[str] = set()
    while general is not None and general not in seen:
        if general == definition.key:
            raise WorldValidationError(f"relation {general!r} is already above itself: a loop")
        seen.add(general)
        above = relations.get(general)
        general = above.sub_property_of if above is not None else None


def _leading_to(key: str, relations: Mapping[str, RelationDef]) -> set[str]:
    """``key`` and the relations whose facts can have one of ``key`` as a consequence."""
    found = {key}
    while more := {
        entry.key
        for entry in relations.values()
        if entry.key not in found and (entry.sub_property_of in found or entry.inverse_of in found)
    }:
        found |= more
    return found


def _can_conflict(relation: RelationDef) -> bool:
    """Whether facts of ``relation`` can contradict each other or the vocabulary."""
    return (
        relation.functional
        or relation.inverse_functional
        or relation.irreflexive
        or relation.asymmetric
        or relation.domain_class is not None
        or relation.range_class not in (None, "value")
    )


def _in_use(what: str, facts: str, named_by: Sequence[str]) -> str:
    """Why an entry can't simply be removed."""
    also = f", and named by {', '.join(sorted(named_by))}" if named_by else ""
    return f"{what} is in use: {facts}{also}. Replace it with another to remove it"


#: Who works out what follows from the facts in the background.
REFRESH_ACTOR = "scf:refresh"


def named_among(
    things: Iterable[tuple[EntityData, Sequence[str]]],
    name: str,
    *,
    type_key: str | None,
    classes: Mapping[str, ClassDef],
) -> EntityData | None:
    """The first of ``things`` that ``name`` stands for: exactly, or else but for a suffix."""
    compatible = [
        (entity, names)
        for entity, names in things
        if types_compatible(entity.type_key, type_key, classes)
    ]
    target = normalise_name(name)
    if target:
        for entity, candidate_names in compatible:
            if any(
                candidate.strip() and normalise_name(candidate) == target
                for candidate in candidate_names
            ):
                return entity
    for entity, candidate_names in compatible:
        if any(names_match(name, candidate) for candidate in candidate_names):
            return entity
    return None


def as_held(statement: Statement, fact_id: uuid.UUID, *, now: datetime) -> FactData:
    """The fact that ``statement`` would be, for what is only worked out with."""
    return FactData(
        id=fact_id,
        subject_id=statement.subject_id,
        phrase=statement.phrase,
        predicate_key=statement.predicate_key,
        object_id=statement.object_id,
        value=statement.value,
        value_norm=statement.value_norm,
        layer=statement.layer,
        mood=statement.mood,
        qualifiers=dict(statement.qualifiers),
        confidence=statement.confidence,
        valid_from=statement.valid_from.instant,
        valid_from_precision=statement.valid_from.precision,
        valid_to=statement.valid_to.instant,
        valid_to_precision=statement.valid_to.precision,
        end_derived=statement.end_derived,
        end_after_period=statement.valid_to.end_after_period,
        source_kind=SourceKind.PERSON,
        actor="",
        proposal_id=None,
        supersedes_id=None,
        dedup_key=dedup_key(statement),
        recorded_at=now,
        invalidated_at=None,
        invalidated_reason=None,
    )


def contradictions(
    held: Sequence[FactData],
    relations: Mapping[str, RelationDef],
    *,
    ruled_out: Iterable[Conflict],
    violations: Iterable[Violation],
    tick: Callable[[], object] = lambda: None,
) -> list[Conflict]:
    """What is ``ruled_out`` among the facts of a moment, successions without an order among
    the stated facts ``held`` at any, and what follows from those against what is stated."""
    found = list(ruled_out)
    states = [relation for relation in relations.values() if relation.kind is RelationKind.STATE]
    sides: list[tuple[Literal["subject", "object"], set[str]]] = [
        ("subject", {relation.key for relation in states if relation.functional}),
        ("object", {relation.key for relation in states if relation.inverse_functional}),
    ]
    for side, keys in sides:
        of_keys = [f for f in held if f.predicate_key in keys]
        found.extend(compute_ends(of_keys, side=side, tick=tick)[1])
    typed = {fact.id for fact in held if fact.layer is Layer.TYPED}
    found.extend(
        Conflict(
            kind="reasoning_violation",
            predicate_key=violation.predicate_key,
            subject_id=violation.subject_id,
            object_id=violation.object_id,
            fact_ids=(
                violation.asserted_fact_id,
                *(
                    premise
                    for premise in violation.premise_ids
                    if premise in typed and premise != violation.asserted_fact_id
                ),
            ),
            detail=violation.detail,
        )
        for violation in violations
    )
    return sorted(
        found, key=lambda c: (c.kind, c.predicate_key or "", tuple(str(i) for i in c.fact_ids))
    )


class WorldModelService:
    """Orchestrates the pure domain modules over the repository."""

    def __init__(
        self,
        repo: WorldRepository,
        model_client: ModelClient | None = None,
        clock: Clock | None = None,
        *,
        model: str = "",
    ) -> None:
        self._repo = repo
        self._model_client = model_client
        self._clock = clock or _utc_now
        self._model = model

    @property
    def session(self) -> Session:
        return self._repo.session

    @property
    def repository(self) -> WorldRepository:
        return self._repo

    def _now(self) -> datetime:
        return ensure_utc(self._clock())

    # --- ontology ------------------------------------------------------ #

    def create_class(
        self,
        workspace_id: uuid.UUID,
        *,
        key: str,
        label: str,
        parent_keys: Sequence[str] = (),
        disjoint_with: Sequence[str] = (),
        iri: str | None = None,
    ) -> ClassDef:
        validate_key(key, what="class key")
        if self._repo.get_class(workspace_id, key) is not None:
            raise ConflictError(f"class {key!r} already exists")
        definition = ClassDef(
            key=key,
            label=label,
            parent_keys=tuple(parent_keys),
            disjoint_with=tuple(disjoint_with),
            iri=iri,
        )
        _check_class(definition, self._classes_map(workspace_id))
        return self._repo.insert_class(workspace_id, definition, now=self._now())

    def update_class(
        self,
        workspace_id: uuid.UUID,
        definition: ClassDef,
        *,
        among: Mapping[str, ClassDef] | None = None,
    ) -> VocabularyChange[ClassDef]:
        """Replace the class with ``definition``'s key; the key itself never changes.

        ``among`` is how the classes will be, when this is one of several changes.
        """
        self._repo.lock_names(workspace_id)
        classes = self._classes_map(workspace_id)
        old = classes.get(definition.key)
        if old is None:
            raise NotFoundError(f"no class {definition.key!r}")
        _check_class(definition, classes if among is None else among)
        new = self._repo.update_class(workspace_id, definition, now=self._now())
        linking.look_again(self, workspace_id, "class", new)
        return VocabularyChange(old, new)

    def delete_class(
        self, workspace_id: uuid.UUID, key: str, *, replace_with: str | None = None
    ) -> VocabularyRemoval:
        """Remove a class. One in use goes only when another takes its place everywhere."""
        self._repo.lock_names(workspace_id)  # or a thing could get the class meanwhile
        now = self._now()
        classes = self._classes_map(workspace_id)
        if key not in classes:
            raise NotFoundError(f"no class {key!r}")
        if replace_with is not None and (replace_with == key or replace_with not in classes):
            raise WorldValidationError(f"unknown replacement class {replace_with!r}")
        things = self._repo.count_entities_of_type(workspace_id, key)
        facts = self._repo.count_live_facts_of_type(workspace_id, key)
        old_relations = [
            relation
            for relation in self._repo.list_relations(workspace_id)
            if key in (relation.domain_class, relation.range_class)
        ]
        old_classes = [
            entry
            for entry in classes.values()
            if entry.key != key and key in (*entry.parent_keys, *entry.disjoint_with)
        ]
        if replace_with is None:
            named_by = [c.key for c in old_classes] + [r.key for r in old_relations]
            if things or named_by:
                raise ConflictError(
                    _in_use(f"class {key!r}", f"{facts} facts about {things} things", named_by)
                )
            self._repo.delete_class(workspace_id, key)
            linking.retarget(self, workspace_id, "class", key, None)
            return VocabularyRemoval(classes[key])

        def swap(keys: Sequence[str], owner: str) -> tuple[str, ...]:
            swapped = (replace_with if item == key else item for item in keys)
            return tuple(dict.fromkeys(item for item in swapped if item != owner))

        new_classes = [
            replace(
                entry,
                parent_keys=swap(entry.parent_keys, entry.key),
                disjoint_with=swap(entry.disjoint_with, entry.key),
            )
            for entry in old_classes
        ]
        after = {name: entry for name, entry in classes.items() if name != key}
        after |= {entry.key: entry for entry in new_classes}
        for entry in new_classes:
            _check_class(entry, after)
        changes: list[VocabularyChange[ClassDef | RelationDef]] = [
            VocabularyChange(old, self._repo.update_class(workspace_id, new, now=now))
            for old, new in zip(old_classes, new_classes, strict=True)
        ]
        for relation in old_relations:
            new_relation = replace(
                relation,
                domain_class=(
                    replace_with if relation.domain_class == key else relation.domain_class
                ),
                range_class=replace_with if relation.range_class == key else relation.range_class,
            )
            changes.append(
                VocabularyChange(
                    relation, self._repo.update_relation(workspace_id, new_relation, now=now)
                )
            )
        self._repo.retype_entities(workspace_id, key, replace_with, now=now)
        self._repo.delete_class(workspace_id, key)
        linking.retarget(self, workspace_id, "class", key, classes[replace_with])
        return VocabularyRemoval(classes[key], replace_with, things, tuple(changes))

    def list_classes(self, workspace_id: uuid.UUID) -> list[ClassDef]:
        return self._repo.list_classes(workspace_id)

    def _classes_map(self, workspace_id: uuid.UUID) -> dict[str, ClassDef]:
        return {entry.key: entry for entry in self._repo.list_classes(workspace_id)}

    def create_relation(
        self,
        workspace_id: uuid.UUID,
        *,
        key: str,
        label: str,
        kind: RelationKind,
        domain_class: str | None = None,
        range_class: str | None = None,
        functional: bool = False,
        inverse_functional: bool = False,
        transitive: bool = False,
        symmetric: bool = False,
        asymmetric: bool = False,
        irreflexive: bool = False,
        value_type: ValueType = ValueType.TEXT,
        value_unit: str | None = None,
        value_choices: Sequence[str] = (),
        inverse_of: str | None = None,
        sub_property_of: str | None = None,
        iri: str | None = None,
    ) -> RelationDef:
        validate_key(key, what="relation key")
        relations = self._relations_map(workspace_id)
        if key in relations:
            raise ConflictError(f"relation {key!r} already exists")
        definition = RelationDef(
            key=key,
            label=label,
            kind=kind,
            domain_class=domain_class,
            range_class=range_class,
            functional=functional,
            inverse_functional=inverse_functional,
            transitive=transitive,
            symmetric=symmetric,
            asymmetric=asymmetric,
            irreflexive=irreflexive,
            value_type=value_type,
            value_unit=value_unit,
            value_choices=tuple(value_choices),
            inverse_of=inverse_of,
            sub_property_of=sub_property_of,
            iri=iri,
        )
        definition = _with_values(definition)
        _check_relation(definition, relations, self._classes_map(workspace_id))
        return self._repo.insert_relation(workspace_id, definition, now=self._now())

    def update_relation(
        self,
        workspace_id: uuid.UUID,
        definition: RelationDef,
        *,
        among: tuple[Mapping[str, RelationDef], Mapping[str, ClassDef]] | None = None,
    ) -> VocabularyChange[RelationDef]:
        """Replace the relation with ``definition``'s key, and end its facts by its new rules.

        The key itself never changes. What the rules worked out follows at the next derive.
        ``among`` is how the relations and classes will be, when this is one of several changes.
        """
        self._repo.lock_names(workspace_id)
        now = self._now()
        old = self._declared_relation(workspace_id, definition.key)
        relations, classes = among or (
            self._relations_map(workspace_id),
            self._classes_map(workspace_id),
        )
        definition = _with_values(definition)
        _check_relation(definition, relations, classes)
        new = self._repo.update_relation(workspace_id, definition, now=now)
        if new.kind is RelationKind.STATE and (new.functional or new.inverse_functional):
            self._close_after(workspace_id, new, now=now)
        else:  # nothing ends a fact of this relation any more: reopen what did
            facts = self._repo.group_facts(workspace_id, as_of=now, predicate_key=new.key)
            closures, _ = compute_ends(facts, sides=())
            self._apply_closures(workspace_id, closures, facts, now=now)
        linking.look_again(self, workspace_id, "relation", new)
        return VocabularyChange(old, new)

    def delete_relation(
        self, workspace_id: uuid.UUID, key: str, *, replace_with: str | None = None
    ) -> VocabularyRemoval:
        """Remove a relation. One in use goes only when another takes its place everywhere.

        Its live facts are then corrected to the other relation, quotes included.
        """
        self._repo.lock_names(workspace_id)  # or a fact could get the relation meanwhile
        now = self._now()
        old = self._declared_relation(workspace_id, key)
        relations = self._repo.list_relations(workspace_id)
        naming = [r for r in relations if r.key != key and key in (r.inverse_of, r.sub_property_of)]
        facts = self._repo.group_facts(workspace_id, as_of=now, predicate_key=key)
        if replace_with is None:
            if facts or naming:
                raise ConflictError(
                    _in_use(f"relation {key!r}", f"{len(facts)} facts", [r.key for r in naming])
                )
            self._repo.delete_relation(workspace_id, key)
            linking.retarget(self, workspace_id, "relation", key, None)
            return VocabularyRemoval(old)
        target = self._repo.get_relation(workspace_id, replace_with)
        if target is None or replace_with in (key, KNOWN_AS_KEY):
            raise WorldValidationError(f"unknown replacement relation {replace_with!r}")
        if target.kind is not old.kind:
            raise WorldValidationError(
                f"relation {key!r} can only be replaced by another {old.kind.value}"
            )

        def swap(named: str | None, owner: str) -> str | None:
            swapped = replace_with if named == key else named
            return None if swapped == owner else swapped

        new_relations = [
            replace(
                relation,
                inverse_of=swap(relation.inverse_of, relation.key),
                sub_property_of=swap(relation.sub_property_of, relation.key),
            )
            for relation in naming
        ]
        after = {r.key: r for r in (*relations, *new_relations) if r.key != key}
        classes = self._classes_map(workspace_id)
        for relation in new_relations:
            _check_relation(relation, after, classes)
        changes: list[VocabularyChange[ClassDef | RelationDef]] = [
            VocabularyChange(before, self._repo.update_relation(workspace_id, new, now=now))
            for before, new in zip(naming, new_relations, strict=True)
        ]
        self._restate(workspace_id, facts, target, now=now)
        self._repo.delete_relation(workspace_id, key)
        linking.retarget(self, workspace_id, "relation", key, target)
        return VocabularyRemoval(old, replace_with, len(facts), tuple(changes))

    def _restate(
        self,
        workspace_id: uuid.UUID,
        facts: Sequence[FactData],
        relation: RelationDef,
        *,
        now: datetime,
    ) -> None:
        """Correct live ``facts`` to say ``relation`` instead; what was worked out goes."""
        quotes = self._repo.evidence_for(workspace_id, [fact.id for fact in facts])
        for fact in facts:
            worked_out = fact.layer is Layer.DERIVED
            self._repo.invalidate_fact(
                workspace_id,
                fact.id,
                reason=InvalidatedReason.UNDERIVED if worked_out else InvalidatedReason.SUPERSEDED,
                now=now,
            )
            if worked_out:
                continue
            statement = replace(fact.to_statement(), predicate_key=relation.key)
            if fact.source_kind is SourceKind.RULE:  # in the vocabulary's words, not a document's
                statement = replace(statement, phrase=relation.label)
            if fact.end_derived:  # another relation's rules ended it: these ones decide anew
                statement = replace(statement, valid_to=WorldBound.unknown(), end_derived=False)
            statement, _ = self._validate_statement(workspace_id, statement)
            restated, _ = self._repo.insert_fact(
                workspace_id,
                statement,
                source_kind=fact.source_kind,
                actor=fact.actor,
                proposal_id=fact.proposal_id,
                supersedes_id=fact.id,
                now=now,
                copied=True,
            )
            self._copy_evidence(workspace_id, quotes.get(fact.id, []), restated, now=now)
            self._repo.carry_fact_links(workspace_id, fact.id, restated.id, now=now)
        self._close_after(workspace_id, relation, now=now)

    def _copy_evidence(
        self,
        workspace_id: uuid.UUID,
        quotes: Sequence[EvidenceData],
        to: FactData,
        *,
        now: datetime,
    ) -> None:
        for quote in quotes:
            self._repo.insert_evidence(
                workspace_id,
                fact_id=to.id,
                source_ref=quote.source_ref,
                chunk_index=quote.chunk_index,
                quote=quote.quote,
                start_offset=quote.start_offset,
                end_offset=quote.end_offset,
                doc_time=quote.doc_time,
                document_id=quote.document_id,
                now=now,
            )

    def check_vocabulary(self, workspace_id: uuid.UUID) -> list[VocabularyProblem]:
        """What is wrong with the vocabulary as it stands (:mod:`scf_world.vocabulary`)."""
        used_classes, used_relations = self._repo.keys_in_use(workspace_id)
        return check_vocabulary(
            self._classes_map(workspace_id),
            self._relations_map(workspace_id),
            used_classes=used_classes,
            used_relations=used_relations,
        )

    def _declared_relation(self, workspace_id: uuid.UUID, key: str) -> RelationDef:
        relation = self._repo.get_relation(workspace_id, key)
        if relation is not None:
            return relation
        if key in SYSTEM_RELATIONS:
            raise WorldValidationError("SCF uses this relation itself, so it stays as it is")
        raise NotFoundError(f"no relation {key!r}")

    def get_relation(self, workspace_id: uuid.UUID, key: str) -> RelationDef | None:
        row = self._repo.get_relation(workspace_id, key)
        if row is not None:
            return row
        return SYSTEM_RELATIONS.get(key)

    def list_relations(self, workspace_id: uuid.UUID) -> list[RelationDef]:
        rows = self._repo.list_relations(workspace_id)
        declared = {row.key for row in rows}
        system = [row for key, row in SYSTEM_RELATIONS.items() if key not in declared]
        return sorted([*rows, *system], key=lambda row: row.key)

    def _relations_map(self, workspace_id: uuid.UUID) -> dict[str, RelationDef]:
        return {row.key: row for row in self.list_relations(workspace_id)}

    # --- statement plumbing -------------------------------------------- #

    def _entity_or_404(self, workspace_id: uuid.UUID, entity_id: uuid.UUID) -> EntityData:
        entity = self._repo.get_entity(workspace_id, entity_id)
        if entity is None:
            raise NotFoundError(f"no entity {entity_id}")
        return entity

    def _names_by_entity(
        self, workspace_id: uuid.UUID, *, now: datetime
    ) -> dict[uuid.UUID, list[str]]:
        names: dict[uuid.UUID, list[str]] = {}
        for fact in self._repo.query_facts(
            workspace_id, at=now, as_of=now, predicate_key=KNOWN_AS_KEY
        ):
            if fact.value:
                names.setdefault(fact.subject_id, []).append(fact.value)
        return names

    def _recall(
        self,
        workspace_id: uuid.UUID,
        name: str,
        *,
        type_key: str | None,
        now: datetime,
    ) -> EntityData | None:
        """Channel-1 recall: type-compatible name match, exact before suffix.

        Two passes over the earliest-created-first candidates: an exact
        normalised match always wins, even over an older entity that only
        matches after corporate-suffix stripping.
        """
        return named_among(
            self._nameable(workspace_id, now=now),
            name,
            type_key=type_key,
            classes=self._classes_map(workspace_id),
        )

    def _nameable(
        self, workspace_id: uuid.UUID, *, now: datetime
    ) -> list[tuple[EntityData, list[str]]]:
        """The things a name can stand for, each with its names, the earliest first."""
        names = self._names_by_entity(workspace_id, now=now)
        return [
            (entity, [entity.label, *names.get(entity.id, [])])
            for entity in self._repo.list_entities(workspace_id)
            if not entity.described  # described things are never recalled
        ]

    def _assert_known_as(
        self,
        workspace_id: uuid.UUID,
        entity: EntityData,
        name: str,
        *,
        source_kind: SourceKind,
        actor: str,
        proposal_id: uuid.UUID | None,
        evidence: Mapping[str, Any] | None,
        now: datetime,
    ) -> None:
        existing = {
            normalise_name(value)
            for value in self._names_by_entity(workspace_id, now=now).get(entity.id, [])
        }
        if normalise_name(name) in existing:
            return
        statement = Statement(
            subject_id=entity.id,
            phrase=KNOWN_AS_RELATION.label,
            predicate_key=KNOWN_AS_KEY,
            object_id=None,
            value=name,
            layer=Layer.TYPED,
        )
        fact, _created = self._repo.insert_fact(
            workspace_id,
            statement,
            source_kind=source_kind,
            actor=actor,
            proposal_id=proposal_id,
            now=now,
        )
        if evidence is not None:
            self._repo.insert_evidence(workspace_id, fact_id=fact.id, now=now, **evidence)

    def _recall_or_create(
        self,
        workspace_id: uuid.UUID,
        name: str,
        *,
        type_key: str | None,
        source_kind: SourceKind,
        actor: str,
        proposal_id: uuid.UUID | None,
        evidence: Mapping[str, Any] | None,
        now: datetime,
    ) -> tuple[EntityData, bool, bool]:
        entity = self._recall(workspace_id, name, type_key=type_key, now=now)
        created = False
        typed = False
        if entity is None:
            entity = self._repo.insert_entity(
                workspace_id,
                label=name,
                type_key=type_key,
                type_source=(
                    ("person" if source_kind is SourceKind.PERSON else "model")
                    if type_key is not None
                    else None
                ),
                now=now,
            )
            created = True
            typed = type_key is not None
        elif type_key is not None and entity.type_key is None:
            entity = self._repo.set_entity_type(
                workspace_id,
                entity.id,
                type_key=type_key,
                source="person" if source_kind is SourceKind.PERSON else "model",
                now=now,
            )
            typed = True
        self._assert_known_as(
            workspace_id,
            entity,
            name,
            source_kind=source_kind,
            actor=actor,
            proposal_id=proposal_id,
            evidence=evidence,
            now=now,
        )
        return entity, created, typed

    def change_entity(
        self,
        workspace_id: uuid.UUID,
        entity_id: uuid.UUID,
        *,
        label: str | None = None,
        type_key: str | None = None,
        actor: str,
    ) -> tuple[EntityData, EntityData]:
        """Rename a thing or change its kind, as a person; what it was, and what it is.

        Its old name still finds it, and a read at an earlier moment shows what it was.
        """
        self._repo.lock_names(workspace_id)
        now = self._now()
        self._entity_or_404(workspace_id, entity_id)
        resolved = self._resolve_id(entity_id, self._merge_map(workspace_id, as_of=now))
        old = self._entity_or_404(workspace_id, resolved)
        if label is not None and not label.strip():
            raise WorldValidationError("a thing needs a name")
        self._check_type(workspace_id, type_key)
        new_label = label.strip() if label is not None else old.label
        new_type = type_key if type_key is not None else old.type_key
        if (new_label, new_type) == (old.label, old.type_key):
            return old, old
        new = self._repo.change_entity(
            workspace_id, resolved, label=new_label, type_key=new_type, now=now
        )
        if new.label != old.label:
            for name in (old.label, new.label):
                self._assert_known_as(
                    workspace_id,
                    new,
                    name,
                    source_kind=SourceKind.PERSON,
                    actor=actor,
                    proposal_id=None,
                    evidence=None,
                    now=now,
                )
        return old, new

    def _adjust_for_relation(self, statement: Statement, relation: RelationDef | None) -> Statement:
        if relation is None:
            return statement
        statement = replace(statement, value_norm=relation.read(statement.value))
        if relation.kind is RelationKind.EVENT and statement.valid_from.instant is not None:
            start = statement.valid_from
            start_instant = start.instant
            assert start_instant is not None
            return replace(
                statement,
                valid_to=WorldBound(
                    instant=period_end(start_instant, start.precision),
                    precision=start.precision,
                    end_after_period=True,
                ),
                end_derived=False,
            )
        if relation.kind is RelationKind.ETERNAL:
            return replace(
                statement,
                valid_from=WorldBound.unknown(),
                valid_to=WorldBound.unknown(),
                end_derived=False,
                known_on=WorldBound.unknown(),
            )
        return statement

    def _validate_statement(
        self, workspace_id: uuid.UUID, statement: Statement
    ) -> tuple[Statement, RelationDef | None]:
        fitted = self._fitted(workspace_id, statement)
        self._entity_or_404(workspace_id, statement.subject_id)
        if statement.object_id is not None:
            self._entity_or_404(workspace_id, statement.object_id)
        return fitted

    def _fitted(
        self, workspace_id: uuid.UUID, statement: Statement
    ) -> tuple[Statement, RelationDef | None]:
        """``statement`` as its relation has it, and that relation; its things are not checked."""
        if statement.layer is Layer.DERIVED:
            raise WorldValidationError("derived facts are written only by reasoning")
        relation: RelationDef | None = None
        if statement.predicate_key is not None:
            relation = self.get_relation(workspace_id, statement.predicate_key)
            if relation is None:
                raise WorldValidationError(f"unknown relation key {statement.predicate_key!r}")
            if statement.layer is Layer.OPEN:
                statement = replace(statement, layer=Layer.TYPED)
            if relation.range_class == "value" and statement.object_id is not None:
                raise WorldValidationError(
                    f"relation {relation.key!r} takes a literal value, not an entity"
                )
            if relation.range_class not in (None, "value") and statement.value is not None:
                raise WorldValidationError(
                    f"relation {relation.key!r} takes an entity, not a literal value"
                )
            start_bound, end_bound = statement.valid_from, statement.valid_to
            if (
                relation.kind is RelationKind.STATE
                and start_bound.instant is not None
                and end_bound.instant is not None
                and end_bound.end_after_period
                and end_bound.precision == start_bound.precision
                and end_bound.instant == period_end(start_bound.instant, start_bound.precision)
            ):
                # Equal stated ends ("2024-06-01" to "2024-06-01") parse to
                # exactly the start's own period — not a stated span.
                raise WorldValidationError("a state span needs valid_to after valid_from")
        elif statement.layer is Layer.TYPED:
            raise WorldValidationError("a typed fact needs a predicate_key")
        return self._adjust_for_relation(statement, relation), relation

    def _parse_input_bound(self, text: str | None, *, is_end: bool) -> WorldBound:
        try:
            return parse_bound(text, is_end=is_end)
        except (ValueError, OverflowError) as exc:
            raise WorldValidationError(str(exc)) from exc

    def _check_type(self, workspace_id: uuid.UUID, type_key: str | None) -> None:
        if type_key is None:
            return
        validate_key(type_key, what="entity type key")
        if self._repo.get_class(workspace_id, type_key) is None:
            raise WorldValidationError(f"unknown entity type {type_key!r}")

    def _resolve_input(
        self,
        workspace_id: uuid.UUID,
        inp: StatementInput,
        *,
        source_kind: SourceKind,
        actor: str,
        proposal_id: uuid.UUID | None,
        now: datetime,
    ) -> tuple[Statement, tuple[uuid.UUID, ...], tuple[uuid.UUID, ...]]:
        created_ids: list[uuid.UUID] = []
        typed_ids: list[uuid.UUID] = []

        def named(name: str, type_key: str | None) -> uuid.UUID:
            thing, made, typed = self._recall_or_create(
                workspace_id,
                name,
                type_key=type_key,
                source_kind=source_kind,
                actor=actor,
                proposal_id=proposal_id,
                evidence=None,
                now=now,
            )
            if made:
                created_ids.append(thing.id)
            if typed:
                typed_ids.append(thing.id)
            return thing.id

        statement = self._statement_of(workspace_id, inp, named)
        return statement, tuple(created_ids), tuple(typed_ids)

    def _statement_of(
        self,
        workspace_id: uuid.UUID,
        inp: StatementInput,
        named: Callable[[str, str | None], uuid.UUID],
    ) -> Statement:
        """What a caller claims, with ``named`` giving the thing of a name and a kind."""
        self._check_type(workspace_id, inp.subject_type)
        self._check_type(workspace_id, inp.object_type)
        if (inp.subject_id is None) == (inp.subject_name is None):
            raise WorldValidationError("give exactly one of subject_id and subject_name")
        targets = sum(
            candidate is not None for candidate in (inp.object_id, inp.object_name, inp.value)
        )
        if targets != 1:
            raise WorldValidationError("give exactly one of object_id, object_name and value")
        if inp.subject_id is not None:
            subject_id = self._entity_or_404(workspace_id, inp.subject_id).id
        else:
            assert inp.subject_name is not None
            subject_id = named(inp.subject_name, inp.subject_type)
        object_id: uuid.UUID | None = None
        if inp.object_id is not None:
            object_id = self._entity_or_404(workspace_id, inp.object_id).id
        elif inp.object_name is not None:
            object_id = named(inp.object_name, inp.object_type)
        layer = inp.layer or (Layer.TYPED if inp.predicate_key else Layer.OPEN)
        return Statement(
            subject_id=subject_id,
            phrase=inp.phrase,
            predicate_key=inp.predicate_key,
            object_id=object_id,
            value=inp.value,
            layer=layer,
            mood=inp.mood,
            qualifiers=dict(inp.qualifiers),
            confidence=inp.confidence,
            valid_from=self._parse_input_bound(inp.valid_from_text, is_end=False),
            valid_to=self._parse_input_bound(inp.valid_to_text, is_end=True),
        )

    # --- writes -------------------------------------------------------- #

    def _read_again(self, workspace_id: uuid.UUID, stated: Statement, *, now: datetime) -> None:
        """Facts from before their relation said what its values are take on what ``stated``,
        in the same words, now means (#769)."""
        if stated.predicate_key is None or stated.value is None:
            return
        for fact in self._repo.group_facts(
            workspace_id,
            as_of=now,
            predicate_key=stated.predicate_key,
            subject_ids=[stated.subject_id],
        ):
            if (
                fact.layer is not Layer.DERIVED
                and fact.value_norm != stated.value_norm
                and normalise_value(fact.value or "") == normalise_value(stated.value)
            ):
                self._replace_fact(
                    workspace_id,
                    fact,
                    replace(fact.to_statement(), value_norm=stated.value_norm),
                    now=now,
                )

    def _closed_form(
        self,
        workspace_id: uuid.UUID,
        statement: Statement,
        relation: RelationDef | None,
        now: datetime,
    ) -> Statement:
        """The candidate as temporal closing would leave it, pre-insert.

        Dedup keys on the stored bounds, so re-asserting a fact whose
        live copy was closed must present the *closed* statement to
        ``insert_fact`` — otherwise the open-ended insert succeeds and
        closing tombstones it in the same transaction, leaving an
        orphan superseded row on every repeat.
        """
        if relation is None or relation.kind is not RelationKind.STATE:
            return statement
        if statement.layer is Layer.DERIVED:
            return statement
        if not (relation.functional or relation.inverse_functional):
            return statement
        sides: list[Literal["subject", "object"]] = []
        if relation.functional:
            sides.append("subject")
        if relation.inverse_functional:
            sides.append("object")
        provisional = as_held(statement, uuid.uuid4(), now=now)
        live = [
            fact
            for fact in self._repo.group_facts(workspace_id, as_of=now, predicate_key=relation.key)
            if fact.layer is not Layer.DERIVED
        ]
        merged = self._merged_view(workspace_id, [*live, provisional], as_of=now)
        closures, _ = compute_ends(merged, sides=sides)
        for closure in closures:
            if closure.fact_id == provisional.id and not closure.new_valid_to.is_unknown:
                return replace(statement, valid_to=closure.new_valid_to, end_derived=True)
        return statement

    def assert_statement(
        self,
        workspace_id: uuid.UUID,
        statement: Statement,
        *,
        source_kind: SourceKind,
        actor: str,
        proposal_id: uuid.UUID | None = None,
    ) -> AssertResult:
        """Assert one resolved statement (dedup returns the live fact)."""
        self._repo.lock_names(workspace_id)
        now = self._now()
        adjusted, relation = self._validate_statement(workspace_id, statement)
        self._read_again(workspace_id, adjusted, now=now)
        adjusted = self._closed_form(workspace_id, adjusted, relation, now)
        fact, created = self._repo.insert_fact(
            workspace_id,
            adjusted,
            source_kind=source_kind,
            actor=actor,
            proposal_id=proposal_id,
            now=now,
        )
        if created:
            self._close_after(workspace_id, relation, now=now)
            fact = self._live_version(workspace_id, fact)
        return AssertResult(fact=fact, created=created)

    def assert_input(
        self,
        workspace_id: uuid.UUID,
        inp: StatementInput,
        *,
        source_kind: SourceKind,
        actor: str,
        proposal_id: uuid.UUID | None = None,
    ) -> AssertResult:
        """Resolve a caller-stated claim (names allowed) and assert it."""
        self._repo.lock_names(workspace_id)
        now = self._now()
        statement, created_ids, typed_ids = self._resolve_input(
            workspace_id,
            inp,
            source_kind=source_kind,
            actor=actor,
            proposal_id=proposal_id,
            now=now,
        )
        adjusted, relation = self._validate_statement(workspace_id, statement)
        self._read_again(workspace_id, adjusted, now=now)
        adjusted = self._closed_form(workspace_id, adjusted, relation, now)
        fact, created = self._repo.insert_fact(
            workspace_id,
            adjusted,
            source_kind=source_kind,
            actor=actor,
            proposal_id=proposal_id,
            now=now,
        )
        if created:
            self._close_after(workspace_id, relation, now=now)
            fact = self._live_version(workspace_id, fact)
        elif fact.source_kind in (SourceKind.DOCUMENT, SourceKind.RULE):
            self._stands_without(workspace_id, fact, source_kind, now=now)
        return AssertResult(
            fact=fact,
            created=created,
            created_entity_ids=created_ids,
            typed_entity_ids=typed_ids,
        )

    def _stands_without(
        self, workspace_id: uuid.UUID, fact: FactData, source_kind: SourceKind, *, now: datetime
    ) -> None:
        """Record that someone states ``fact`` too, so it outlives the documents and the link
        it is from."""
        quotes = self._repo.evidence_for(workspace_id, [fact.id]).get(fact.id, [])
        if any(quote.document_id is None for quote in quotes):
            return
        self._repo.insert_evidence(
            workspace_id,
            fact_id=fact.id,
            source_ref=source_kind.value,
            chunk_index=0,
            quote=ALSO_ENTERED,
            start_offset=0,
            end_offset=0,
            doc_time=None,
            now=now,
        )

    def supersede(
        self,
        workspace_id: uuid.UUID,
        fact_id: uuid.UUID,
        inp: StatementInput,
        *,
        source_kind: SourceKind,
        actor: str,
    ) -> AssertResult:
        """Correct a fact: invalidate the old row, then insert its successor."""
        self._repo.lock_names(workspace_id)
        now = self._now()
        old = self._repo.get_fact(workspace_id, fact_id)
        if old is None:
            raise NotFoundError(f"no fact {fact_id}")
        if old.invalidated_at is not None:
            raise ConflictError(f"fact {fact_id} is already invalidated")
        statement, created_ids, typed_ids = self._resolve_input(
            workspace_id,
            inp,
            source_kind=source_kind,
            actor=actor,
            proposal_id=None,
            now=now,
        )
        # The document still says it on its day; only what it says is put right.
        statement = statement.known_true_on(old.known_bound)
        adjusted, relation = self._validate_statement(workspace_id, statement)
        # Invalidate first, then insert (one transaction, in that order), so
        # the live-dedup index never sees both rows as live duplicates.
        self._repo.invalidate_fact(
            workspace_id, fact_id, reason=InvalidatedReason.SUPERSEDED, now=now
        )
        words = linking.withdraw_words_of(
            self, workspace_id, fact_id, reason=InvalidatedReason.SUPERSEDED, now=now
        )
        adjusted = self._closed_form(workspace_id, adjusted, relation, now)
        fact, created = self._repo.insert_fact(
            workspace_id,
            adjusted,
            source_kind=source_kind,
            actor=actor,
            supersedes_id=fact_id,
            now=now,
        )
        if not created:
            raise ConflictError(
                f"correction of {fact_id} duplicates live fact {fact.id}; retract instead"
            )
        old_relation = (
            self.get_relation(workspace_id, old.predicate_key)
            if old.predicate_key is not None
            else None
        )
        self._close_after(workspace_id, relation, now=now)
        if old_relation is not None and (relation is None or old_relation.key != relation.key):
            self._close_after(workspace_id, old_relation, now=now)
        self._taken_back(workspace_id, [fact.proposal_id for fact in (old, *words)])
        return AssertResult(
            fact=self._live_version(workspace_id, fact),
            created=created,
            created_entity_ids=created_ids,
            typed_entity_ids=typed_ids,
        )

    def retract(self, workspace_id: uuid.UUID, fact_id: uuid.UUID, *, actor: str) -> FactData:
        """Invalidate a fact as retracted; derived ends recompute after it."""
        self._repo.lock_names(workspace_id)
        now = self._now()
        old = self._repo.get_fact(workspace_id, fact_id)
        if old is None:
            raise NotFoundError(f"no fact {fact_id}")
        result = self._repo.invalidate_fact(
            workspace_id, fact_id, reason=InvalidatedReason.RETRACTED, now=now
        )
        words = linking.withdraw_words_of(
            self, workspace_id, fact_id, reason=InvalidatedReason.RETRACTED, now=now
        )
        relation = (
            self.get_relation(workspace_id, old.predicate_key)
            if old.predicate_key is not None
            else None
        )
        self._close_after(workspace_id, relation, now=now)
        self._taken_back(workspace_id, [fact.proposal_id for fact in (old, *words)])
        return result

    def _taken_back(
        self, workspace_id: uuid.UUID, proposal_ids: Iterable[uuid.UUID | None]
    ) -> None:
        """A person took back what came of these suggestions."""
        auto_accept.reversed_by_person(self, workspace_id, proposal_ids)

    def confirm(self, workspace_id: uuid.UUID, fact_id: uuid.UUID, *, actor: str) -> FactData:
        """A person says a fact is right: it is no longer one to look at, nor checked again."""
        fact = self.get_fact(workspace_id, fact_id)
        if not fact.is_live:
            raise ConflictError("the fact is no longer held")
        self._repo.confirm_fact(workspace_id, fact_id, decided_by=actor)
        return fact

    # --- temporal closing application ----------------------------------- #

    def _close_after(
        self, workspace_id: uuid.UUID, relation: RelationDef | None, *, now: datetime
    ) -> None:
        """Recompute derived ends for one functional state relation."""
        if relation is None or relation.kind is not RelationKind.STATE:
            return
        if not (relation.functional or relation.inverse_functional):
            return
        facts = [
            fact
            for fact in self._repo.group_facts(workspace_id, as_of=now, predicate_key=relation.key)
            if fact.layer is not Layer.DERIVED
        ]
        sides: list[Literal["subject", "object"]] = []
        if relation.functional:
            sides.append("subject")
        if relation.inverse_functional:
            sides.append("object")
        merged = self._merged_view(workspace_id, facts, as_of=now)
        closures, _ = compute_ends(merged, sides=sides)
        self._apply_closures(workspace_id, closures, facts, now=now)

    def _close_all(self, workspace_id: uuid.UUID, *, now: datetime) -> None:
        for relation in self._repo.list_relations(workspace_id):
            self._close_after(workspace_id, relation, now=now)

    def _apply_closures(
        self,
        workspace_id: uuid.UUID,
        closures: Sequence[Closure],
        facts: Sequence[FactData],
        *,
        now: datetime,
    ) -> None:
        by_id = {fact.id: fact for fact in facts}
        evidence = self._repo.evidence_for(workspace_id, [c.fact_id for c in closures])
        for closure in closures:
            old = by_id.get(closure.fact_id)
            if old is None or old.invalidated_at is not None:
                continue
            current = self._repo.get_fact(workspace_id, old.id)
            if current is None or current.invalidated_at is not None:
                continue
            statement = replace(
                current.to_statement(),
                valid_to=closure.new_valid_to,
                end_derived=not closure.new_valid_to.is_unknown,
            )
            self._repo.invalidate_fact(
                workspace_id,
                current.id,
                reason=InvalidatedReason.SUPERSEDED,
                now=now,
            )
            replacement, _ = self._repo.insert_fact(
                workspace_id,
                statement,
                source_kind=current.source_kind,
                actor=current.actor,
                proposal_id=current.proposal_id,
                supersedes_id=current.id,
                now=now,
                copied=True,
            )
            self._copy_evidence(workspace_id, evidence.get(current.id, []), replacement, now=now)
            self._repo.carry_fact_links(workspace_id, current.id, replacement.id, now=now)

    # --- merges and resolution ------------------------------------------ #

    def _merge_map(self, workspace_id: uuid.UUID, *, as_of: datetime) -> dict[uuid.UUID, uuid.UUID]:
        return {
            merge.merged_id: merge.survivor_id
            for merge in self._repo.list_merges(workspace_id, as_of=as_of)
        }

    def _merged_view(
        self, workspace_id: uuid.UUID, facts: Sequence[FactData], *, as_of: datetime
    ) -> list[FactData]:
        """``facts`` (ids unchanged) about the things the merges say they are about."""
        merge_map = self._merge_map(workspace_id, as_of=as_of)
        return [
            replace(
                fact,
                subject_id=self._resolve_id(fact.subject_id, merge_map),
                object_id=(
                    self._resolve_id(fact.object_id, merge_map)
                    if fact.object_id is not None
                    else None
                ),
            )
            for fact in facts
        ]

    @staticmethod
    def _resolve_id(entity_id: uuid.UUID, merge_map: Mapping[uuid.UUID, uuid.UUID]) -> uuid.UUID:
        current = entity_id
        seen = {current}
        for _ in range(_MAX_MERGE_HOPS):
            nxt = merge_map.get(current)
            if nxt is None or nxt in seen:
                break
            seen.add(nxt)
            current = nxt
        return current

    def _closure_ids(
        self, resolved_id: uuid.UUID, merge_map: Mapping[uuid.UUID, uuid.UUID]
    ) -> list[uuid.UUID]:
        ids = {resolved_id}
        for merged_id in merge_map:
            if self._resolve_id(merged_id, merge_map) == resolved_id:
                ids.add(merged_id)
        return sorted(ids, key=str)

    def _disjoint_kinds(
        self,
        workspace_id: uuid.UUID,
        one: uuid.UUID,
        other: uuid.UUID,
        merge_map: Mapping[uuid.UUID, uuid.UUID],
    ) -> tuple[str, str] | None:
        """The kinds, if any, that keep two things and what is merged into them apart."""
        classes = self._classes_map(workspace_id)

        def kinds(entity_id: uuid.UUID) -> list[str]:
            ids = self._closure_ids(self._resolve_id(entity_id, merge_map), merge_map)
            things = self._repo.entities_by_ids(workspace_id, ids).values()
            return sorted({thing.type_key for thing in things if thing.type_key is not None})

        for a, b in product(kinds(one), kinds(other)):
            if classes_disjoint(a, b, classes):
                return a, b
        return None

    def merge_entities(
        self,
        workspace_id: uuid.UUID,
        *,
        survivor_id: uuid.UUID,
        merged_id: uuid.UUID,
        actor: str,
        reason: str = "",
    ) -> MergeData:
        self._repo.lock_names(workspace_id)
        now = self._now()
        if survivor_id == merged_id:
            raise ConflictError("an entity cannot be merged into itself")
        self._entity_or_404(workspace_id, survivor_id)
        self._entity_or_404(workspace_id, merged_id)
        merge_map = self._merge_map(workspace_id, as_of=now)
        if merged_id in merge_map:
            raise ConflictError(f"entity {merged_id} already has a live merge")
        if survivor_id in merge_map:
            raise ConflictError(
                f"survivor {survivor_id} is itself merged into "
                f"{self._resolve_id(survivor_id, merge_map)}"
            )
        if self._resolve_id(merged_id, merge_map) == self._resolve_id(survivor_id, merge_map):
            raise ConflictError("both ids already resolve to the same entity")
        kinds = self._disjoint_kinds(workspace_id, survivor_id, merged_id, merge_map)
        if kinds is not None:
            raise ConflictError(f"classes {kinds[0]!r} and {kinds[1]!r} are disjoint")
        merge = self._repo.insert_merge(
            workspace_id,
            survivor_id=survivor_id,
            merged_id=merged_id,
            actor=actor,
            reason=reason,
            now=now,
        )
        self._close_all(workspace_id, now=now)
        return merge

    def revert_merge(
        self,
        workspace_id: uuid.UUID,
        merge_id: uuid.UUID,
        *,
        actor: str,
        reason: str | None = None,
    ) -> MergeData:
        """Undo a merge, the ends it gave facts, and what the rules worked out from it."""
        self._repo.lock_names(workspace_id)
        now = self._now()
        merge = self._repo.revert_merge(
            workspace_id, merge_id, reverted_by=actor, reason=reason, now=now
        )
        self._close_all(workspace_id, now=now)
        derived, _, _ = self._consequences(workspace_id, now=now)
        self._withdraw_unfounded(workspace_id, derived, now=now)
        return merge

    def _live_version(self, workspace_id: uuid.UUID, fact: FactData) -> FactData:
        """Follow supersession (e.g. a just-closed fact) to its live copy."""
        current = self._repo.get_fact(workspace_id, fact.id) or fact
        for _ in range(16):
            if current.invalidated_at is None:
                return current
            if current.invalidated_reason is not InvalidatedReason.SUPERSEDED:
                return current
            successor_id = self._repo.successors(workspace_id, [current.id]).get(current.id)
            if successor_id is None:
                return current
            successor = self._repo.get_fact(workspace_id, successor_id)
            if successor is None:
                return current
            current = successor
        return current

    # --- reads ---------------------------------------------------------- #

    def get_fact(self, workspace_id: uuid.UUID, fact_id: uuid.UUID) -> FactData:
        fact = self._repo.get_fact(workspace_id, fact_id)
        if fact is None:
            raise NotFoundError(f"no fact {fact_id}")
        return fact

    def query_facts(
        self,
        workspace_id: uuid.UUID,
        *,
        subject: uuid.UUID | None = None,
        predicate: str | None = None,
        object_id: uuid.UUID | None = None,
        layer: Layer | None = None,
        doubtful: bool = False,
        at: datetime | None = None,
        as_of: datetime | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[FactData]:
        """Facts holding at ``at`` as known at ``as_of`` (merge-aware), oldest first."""
        at_moment = ensure_utc(at) if at is not None else self._now()
        as_of_moment = ensure_utc(as_of) if as_of is not None else self._now()
        merge_map = self._merge_map(workspace_id, as_of=as_of_moment)
        subject_ids = (
            self._closure_ids(self._resolve_id(subject, merge_map), merge_map)
            if subject is not None
            else None
        )
        object_ids = (
            self._closure_ids(self._resolve_id(object_id, merge_map), merge_map)
            if object_id is not None
            else None
        )
        return self._repo.query_facts(
            workspace_id,
            at=at_moment,
            as_of=as_of_moment,
            subject_ids=subject_ids,
            object_ids=object_ids,
            predicate_key=predicate,
            layer=layer,
            doubtful=doubtful,
            limit=limit,
            offset=offset,
        )

    def evidence_for(
        self,
        workspace_id: uuid.UUID,
        fact_ids: Sequence[uuid.UUID],
        *,
        as_of: datetime | None = None,
    ) -> dict[uuid.UUID, list[EvidenceData]]:
        """Each fact's quotes, and those of the words it came from (#762); with ``as_of``,
        those that were recorded by then."""
        words = linking.words_behind(self, workspace_id, fact_ids)
        found = self._repo.evidence_for(
            workspace_id,
            [*fact_ids, *(fact.id for facts in words.values() for fact in facts)],
            as_of=as_of,
        )
        return {
            fact_id: quotes
            for fact_id in fact_ids
            if (
                quotes := [
                    quote
                    for one in (fact_id, *(fact.id for fact in words.get(fact_id, ())))
                    for quote in found.get(one, ())
                ]
            )
        }

    # --- outcome feedback (spec J §2.5) --------------------------------- #

    def record_feedback(
        self,
        workspace_id: uuid.UUID,
        *,
        run_id: uuid.UUID,
        fact_ids: Sequence[uuid.UUID],
        outcome: FeedbackOutcome,
    ) -> int:
        """Write one outcome row per referenced fact; returns rows written.

        Facts that do not exist in this workspace are skipped (a stale or
        foreign ref can never create a row), and a fact the run already has
        a row for is skipped — the write is idempotent per ``(run_id,
        fact_id)`` so a replayed PR webhook changes nothing.
        """
        unique_ids = list(dict.fromkeys(fact_ids))
        known = self._repo.facts_by_ids(workspace_id, unique_ids)
        now = self._now()
        written = 0
        for fact_id in unique_ids:
            if fact_id not in known:
                continue
            if self._repo.insert_feedback(
                workspace_id, fact_id=fact_id, run_id=run_id, outcome=outcome, now=now
            ):
                written += 1
        return written

    def feedback_counts(
        self, workspace_id: uuid.UUID, fact_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[int, int]]:
        """``fact_id -> (reinforced, weakened)`` for the facts that have rows."""
        return self._repo.feedback_counts(workspace_id, fact_ids)

    def list_feedback(
        self,
        workspace_id: uuid.UUID,
        *,
        fact_id: uuid.UUID | None = None,
        run_id: uuid.UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[FeedbackData]:
        return self._repo.list_feedback(
            workspace_id, fact_id=fact_id, run_id=run_id, limit=limit, offset=offset
        )

    def effective_confidences(
        self,
        workspace_id: uuid.UUID,
        facts: Sequence[FactData],
        *,
        now: datetime | None = None,
    ) -> dict[uuid.UUID, float]:
        """Every fact's effective confidence at ``now`` (default: the clock), from the
        feedback there was by then.

        One grouped feedback read for the whole batch; the decay/feedback
        arithmetic is :func:`scf_world.ledger.effective_confidence`.
        """
        moment = ensure_utc(now) if now is not None else self._now()
        counts = self._repo.feedback_counts(
            workspace_id, [fact.id for fact in facts], as_of=moment if now is not None else None
        )
        result: dict[uuid.UUID, float] = {}
        for fact in facts:
            reinforced, weakened = counts.get(fact.id, (0, 0))
            result[fact.id] = effective_confidence(
                fact, reinforced=reinforced, weakened=weakened, now=moment
            )
        return result

    def search_entities(
        self,
        workspace_id: uuid.UUID,
        *,
        q: str | None = None,
        type_key: str | None = None,
        at: datetime | None = None,
        as_of: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[EntityData]:
        return self._repo.search_entities(
            workspace_id,
            q=q,
            type_key=type_key,
            at=ensure_utc(at) if at is not None else self._now(),
            as_of=ensure_utc(as_of) if as_of is not None else self._now(),
            limit=limit,
            offset=offset,
        )

    def get_entity_profile(
        self,
        workspace_id: uuid.UUID,
        entity_id: uuid.UUID,
        *,
        at: datetime | None = None,
        as_of: datetime | None = None,
    ) -> EntityProfile:
        at_moment = ensure_utc(at) if at is not None else self._now()
        as_of_moment = ensure_utc(as_of) if as_of is not None else self._now()
        self._entity_or_404(workspace_id, entity_id)
        merge_map = self._merge_map(workspace_id, as_of=as_of_moment)
        resolved_id = self._resolve_id(entity_id, merge_map)
        entity = self._repo.entities_by_ids(workspace_id, [resolved_id], as_of=as_of_moment)[
            resolved_id
        ]
        closure = self._closure_ids(resolved_id, merge_map)
        facts = self._repo.query_facts(
            workspace_id, at=at_moment, as_of=as_of_moment, subject_ids=closure
        )
        object_of = self._repo.query_facts(
            workspace_id, at=at_moment, as_of=as_of_moment, object_ids=closure
        )
        names = tuple(
            dict.fromkeys(
                fact.value for fact in facts if fact.predicate_key == KNOWN_AS_KEY and fact.value
            )
        )
        others = {fact.object_id for fact in facts if fact.object_id is not None} | {
            fact.subject_id for fact in object_of
        }
        unknown = self._repo.facts_known_later(
            workspace_id, closure, at=at_moment, as_of=as_of_moment
        )
        others |= {end for fact in unknown for end in (fact.subject_id, fact.object_id) if end}
        return EntityProfile(
            entity=entity,
            resolved_id=resolved_id,
            names=names,
            facts=tuple(facts),
            object_of=tuple(object_of),
            neighbours=self._things(workspace_id, others, merge_map, as_of=as_of_moment),
            unknown=tuple(unknown),
        )

    def _things(
        self,
        workspace_id: uuid.UUID,
        entity_ids: Iterable[uuid.UUID],
        merge_map: Mapping[uuid.UUID, uuid.UUID],
        *,
        as_of: datetime,
    ) -> dict[uuid.UUID, EntityData]:
        """What each id is. A merged thing is given as the one it became."""
        resolved = {entity_id: self._resolve_id(entity_id, merge_map) for entity_id in entity_ids}
        entities = self._repo.entities_by_ids(workspace_id, set(resolved.values()), as_of=as_of)
        return {entity_id: entities[became] for entity_id, became in resolved.items()}

    def things_in(
        self,
        workspace_id: uuid.UUID,
        facts: Iterable[FactData],
        *,
        as_of: datetime | None = None,
    ) -> dict[uuid.UUID, EntityData]:
        """What the things at both ends of ``facts`` are, by the id the fact gives."""
        ids = {end for fact in facts for end in (fact.subject_id, fact.object_id) if end}
        moment = ensure_utc(as_of) if as_of is not None else self._now()
        merge_map = self._merge_map(workspace_id, as_of=moment)
        return self._things(workspace_id, ids, merge_map, as_of=moment)

    def why(self, workspace_id: uuid.UUID, facts: Sequence[FactData]) -> dict[uuid.UUID, Why]:
        """How each worked-out fact among ``facts`` was worked out."""
        proofs = {
            fact_id: records[0]
            for fact_id, records in self._repo.derivations_for(
                workspace_id, [fact.id for fact in facts if fact.layer is Layer.DERIVED]
            ).items()
        }
        premises = self._repo.facts_by_ids(
            workspace_id, [premise for proof in proofs.values() for premise in proof.premise_ids]
        )
        return {
            fact_id: Why(proof.rule, tuple(premises[premise] for premise in proof.premise_ids))
            for fact_id, proof in proofs.items()
        }

    def find_entities(
        self,
        workspace_id: uuid.UUID,
        *,
        q: str | None = None,
        type_key: str | None = None,
        without_relation: str | None = None,
        at: datetime | None = None,
        as_of: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[EntityHit], int]:
        """Things by name, by kind or by having no value for a relation, and the total.

        Each is found once, however many were merged into it.
        """
        if (
            without_relation is not None
            and self.get_relation(workspace_id, without_relation) is None
        ):
            raise WorldValidationError(f"unknown relation key {without_relation!r}")
        at_moment = ensure_utc(at) if at is not None else self._now()
        as_of_moment = ensure_utc(as_of) if as_of is not None else self._now()
        merge_map = self._merge_map(workspace_id, as_of=as_of_moment)
        survivors = {merged: self._resolve_id(merged, merge_map) for merged in merge_map}
        found, total = self._repo.find_entities(
            workspace_id,
            q=q,
            type_key=type_key,
            without_relation=without_relation,
            survivors=survivors,
            at=at_moment,
            as_of=as_of_moment,
            limit=limit,
            offset=offset,
        )
        became = {entity.id: entity.id for entity in found}
        became |= {merged: survivor for merged, survivor in survivors.items() if survivor in became}
        names: dict[uuid.UUID, dict[str, None]] = {entity.id: {} for entity in found}
        labels = {
            entity_id: entity.label
            for entity_id, entity in self._repo.entities_by_ids(
                workspace_id, became, as_of=as_of_moment
            ).items()
        }
        for entity_id, root in became.items():
            names[root][labels[entity_id]] = None
        for fact in self._repo.query_facts(
            workspace_id,
            at=at_moment,
            as_of=as_of_moment,
            subject_ids=list(became),
            predicate_key=KNOWN_AS_KEY,
        ):
            if fact.value:
                names[became[fact.subject_id]][fact.value] = None
        counts: dict[uuid.UUID, int] = defaultdict(int)
        for ends, count in self._repo.count_facts(
            workspace_id, list(became), at=at_moment, as_of=as_of_moment
        ).items():
            for root in {became[end] for end in ends if end in became}:
                counts[root] += count
        hits = [EntityHit(entity, tuple(names[entity.id]), counts[entity.id]) for entity in found]
        return hits, total

    def find_paths(
        self,
        workspace_id: uuid.UUID,
        from_id: uuid.UUID,
        to_id: uuid.UUID,
        *,
        max_steps: int = MAX_PATH_STEPS,
        at: datetime | None = None,
        as_of: datetime | None = None,
        limit: int = 10,
    ) -> PathResult:
        """The shortest paths between two things, over facts that are so (no plans).

        Searches from both ends, always from the one with fewer things at its edge, and
        stops where the two meet.
        """
        deadline = time.monotonic() + MAX_PATH_SECONDS
        at_moment = ensure_utc(at) if at is not None else self._now()
        as_of_moment = ensure_utc(as_of) if as_of is not None else self._now()
        merge_map = self._merge_map(workspace_id, as_of=as_of_moment)
        members: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
        for merged in merge_map:
            members[self._resolve_id(merged, merge_map)].append(merged)
        start, end = (
            self._resolve_id(self._entity_or_404(workspace_id, entity_id).id, merge_map)
            for entity_id in (from_id, to_id)
        )
        if start == end:
            raise WorldValidationError("both ids are the same thing")

        graph: dict[uuid.UUID, dict[uuid.UUID, dict[uuid.UUID, Link]]] = defaultdict(dict)
        seen = [{start}, {end}]
        edge = [{start}, {end}]
        left = MAX_PATH_FACTS
        limit_hit: Literal["facts", "time", "paths"] | None = None
        for _ in range(max_steps):
            side = 0 if len(edge[0]) <= len(edge[1]) else 1
            reached: set[uuid.UUID] = set()
            ids = [member for node in edge[side] for member in (node, *members[node])]
            for batch in batched(sorted(ids), _PATH_BATCH, strict=False):
                if time.monotonic() > deadline:
                    limit_hit = "time"
                    break
                links = self._repo.links(
                    workspace_id, batch, at=at_moment, as_of=as_of_moment, limit=left + 1
                )
                if len(links) > left:
                    limit_hit = "facts"
                    links = links[:left]
                left -= len(links)
                for link in links:
                    ends = (
                        self._resolve_id(link.subject_id, merge_map),
                        self._resolve_id(link.object_id, merge_map),
                    )
                    for one, other in (ends, ends[::-1]):
                        graph[one].setdefault(other, {})[link.fact_id] = link
                    reached.update(ends)
                if limit_hit:
                    break
            edge[side] = reached - seen[side]
            seen[side] |= reached
            if limit_hit or not edge[side] or seen[0] & seen[1]:
                break

        # How far each thing is from the end, so that only shortest paths are followed.
        away = {end: 0}
        ring = {end}
        while ring and start not in away:
            ring = {other for node in ring for other in graph[node] if other not in away}
            away |= dict.fromkeys(ring, max(away.values()) + 1)

        paths: list[tuple[uuid.UUID, ...]] = [(start,)] if start in away else []
        for steps_left in range(away.get(start, 0) - 1, -1, -1):
            paths = [
                (*path, other)
                for path in paths
                for other in sorted(graph[path[-1]])
                if away.get(other) == steps_left
            ][: limit + 1]
        if len(paths) > limit:
            limit_hit = limit_hit or "paths"
            paths = paths[:limit]
        return PathResult(
            paths=tuple(
                tuple(
                    PathStep(one, other, tuple(graph[one][other].values())[:_STEP_FACTS])
                    for one, other in pairwise(path)
                )
                for path in paths
            ),
            entities=self._repo.entities_by_ids(
                workspace_id, {n for path in paths for n in path}, as_of=as_of_moment
            ),
            limit_hit=limit_hit,
        )

    def _all_of(self, workspace_id: uuid.UUID, entity_id: uuid.UUID) -> list[uuid.UUID]:
        """The ids of a thing and of the things merged into it."""
        self._entity_or_404(workspace_id, entity_id)
        merge_map = self._merge_map(workspace_id, as_of=self._now())
        return self._closure_ids(self._resolve_id(entity_id, merge_map), merge_map)

    def timeline(
        self,
        workspace_id: uuid.UUID,
        entity_id: uuid.UUID,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[tuple[FactData, str]]:
        """Every fact ever recorded about a thing, in date order, with how it stands."""
        now = self._now()
        ids = self._all_of(workspace_id, entity_id)
        facts = self._repo.facts_about(workspace_id, ids, limit=limit, offset=offset)
        return [(fact, _fact_state(fact, now)) for fact in facts]

    def changes(
        self,
        workspace_id: uuid.UUID,
        entity_id: uuid.UUID | None = None,
        *,
        entity_ids: Sequence[uuid.UUID] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[ChangeEvent]:
        """Facts recorded or invalidated, about one thing, some or any, newest first."""
        about = None
        if entity_id is not None:
            about = self._all_of(workspace_id, entity_id)
        elif entity_ids is not None:
            merges = self._merge_map(workspace_id, as_of=self._now())
            about = sorted(
                {
                    same
                    for thing in entity_ids
                    for same in self._closure_ids(self._resolve_id(thing, merges), merges)
                },
                key=str,
            )
        rows = self._repo.fact_changes(
            workspace_id,
            about,
            since=ensure_utc(since) if since is not None else None,
            until=ensure_utc(until) if until is not None else None,
            limit=limit,
            offset=offset,
        )
        facts = self._repo.facts_by_ids(workspace_id, [fact_id for _, fact_id, _ in rows])
        successors = self._repo.successors(workspace_id, list(facts))
        replaced = [fact.supersedes_id for fact in facts.values() if fact.supersedes_id]
        others = self._repo.facts_by_ids(workspace_id, [*successors.values(), *replaced])
        events: list[ChangeEvent] = []
        for kind, fact_id, moment in rows:
            fact = facts[fact_id]
            if kind == "asserted":
                old = others[fact.supersedes_id] if fact.supersedes_id is not None else None
                events.append(ChangeEvent(kind, fact, moment, old=old, new=fact))
            else:
                new = others[successors[fact_id]] if fact_id in successors else None
                reason = fact.invalidated_reason.value if fact.invalidated_reason else None
                events.append(ChangeEvent(kind, fact, moment, old=fact, new=new, reason=reason))
        return events

    # --- proposals ------------------------------------------------------ #

    def _proposal_type_conflict(
        self, workspace_id: uuid.UUID, inp: StatementInput, *, now: datetime
    ) -> bool:
        """Declared domain/range vs the resolvable entities' types."""
        if inp.predicate_key is None:
            return False
        relation = self.get_relation(workspace_id, inp.predicate_key)
        if relation is None:
            raise WorldValidationError(f"unknown relation key {inp.predicate_key!r}")
        classes = self._classes_map(workspace_id)

        def _type_of(
            entity_id: uuid.UUID | None, name: str | None, stated: str | None
        ) -> str | None:
            if entity_id is not None:
                entity = self._repo.get_entity(workspace_id, entity_id)
                return entity.type_key if entity is not None else None
            if name is not None:
                recalled = self._recall(workspace_id, name, type_key=None, now=now)
                if recalled is not None and recalled.type_key is not None:
                    return recalled.type_key
            return stated

        if relation.domain_class is not None:
            subject_type = _type_of(inp.subject_id, inp.subject_name, inp.subject_type)
            if subject_type is not None and not types_compatible(
                subject_type, relation.domain_class, classes
            ):
                return True
        if relation.range_class not in (None, "value"):
            object_type = _type_of(inp.object_id, inp.object_name, inp.object_type)
            if object_type is not None and not types_compatible(
                object_type, relation.range_class, classes
            ):
                return True
        return False

    def create_proposal(
        self,
        workspace_id: uuid.UUID,
        inp: StatementInput,
        *,
        proposer_kind: SourceKind,
        proposer: str,
        rationale: str = "",
        evidence: Mapping[str, Any] | None = None,
    ) -> ProposalData:
        """Record a machine/person proposal; SCF's own opinion on it follows later (#766).

        ``evidence``, the quote it is made from and where that stands, becomes the fact's
        when it is accepted.
        """
        if proposer_kind is SourceKind.RULE:
            raise WorldValidationError("proposer_kind must be person, agent, mcp or document")
        self._check_type(workspace_id, inp.subject_type)
        self._check_type(workspace_id, inp.object_type)
        for entity_id in (inp.subject_id, inp.object_id):
            if entity_id is not None:
                self._entity_or_404(workspace_id, entity_id)
        now = self._now()
        self.refuse_removed(workspace_id, inp)
        if inp.predicate_key is not None and not self.get_relation(workspace_id, inp.predicate_key):
            raise WorldValidationError(f"unknown relation key {inp.predicate_key!r}")
        payload: dict[str, Any] = {"statement": inp.to_payload(), "identity": inp.identity()}
        if evidence is not None:
            payload["evidence"] = dict(evidence)
        return self._repo.insert_proposal(
            workspace_id,
            kind="fact",
            payload=payload,
            proposer_kind=proposer_kind,
            proposer=proposer,
            rationale=rationale,
            gate={},
            now=now,
        )

    def refuse_removed(self, workspace_id: uuid.UUID, inp: StatementInput) -> None:
        """Raise when ``inp`` says what was removed for good."""
        removals = self._repo.removals(workspace_id)
        if removals.refuses(
            removals.statement(
                _given(inp.subject_id, inp.subject_name),
                _given(inp.phrase, inp.predicate_key),
                _given(inp.object_id, inp.object_name, inp.value),
            )
        ):
            raise RemovedError("this fact was removed for good, so it can't be suggested again")

    def suggest_withdrawal(
        self,
        workspace_id: uuid.UUID,
        fact_id: uuid.UUID,
        *,
        proposer_kind: SourceKind,
        proposer: str,
        rationale: str,
    ) -> ProposalData:
        """Suggest that a fact is withdrawn; somebody else decides."""
        if not self.get_fact(workspace_id, fact_id).is_live:
            raise ConflictError(f"fact {fact_id} is already withdrawn")
        return self._repo.insert_proposal(
            workspace_id,
            kind="withdraw",
            payload={},
            proposer_kind=proposer_kind,
            proposer=proposer,
            rationale=rationale,
            gate={},
            now=self._now(),
            fact_id=fact_id,
        )

    def gate_inputs(
        self, workspace_id: uuid.UUID, proposal: ProposalData
    ) -> tuple[bool, list[Precedent]]:
        """Whether a suggested fact breaks the vocabulary, and what people said of it before."""
        statement, identity = proposal.payload.get("statement"), proposal.payload.get("identity")
        if proposal.kind != "fact" or not isinstance(statement, Mapping):
            return False, []
        try:
            conflict = self._proposal_type_conflict(
                workspace_id, StatementInput.from_payload(statement), now=self._now()
            )
        except WorldValidationError:  # its relation went since
            conflict = True
        return conflict, [
            Precedent(
                human=not by_policy(past.decided_by),
                decision="accept" if past.status is ProposalStatus.ACCEPTED else "reject",
            )
            for past in self._repo.list_decided_proposals(workspace_id)
            if past.payload.get("identity") == identity and past.decided_by is not None
        ]

    def list_proposals(
        self,
        workspace_id: uuid.UUID,
        *,
        status: ProposalStatus | None = None,
        kinds: Sequence[str] = (),
        automatic: bool = False,
        oldest_first: bool = False,
        limit: int | None = 100,
        offset: int = 0,
    ) -> list[ProposalData]:
        return self._repo.list_proposals(
            workspace_id,
            status=status,
            kinds=kinds,
            automatic=automatic,
            oldest_first=oldest_first,
            limit=limit,
            offset=offset,
        )

    def get_proposal(self, workspace_id: uuid.UUID, proposal_id: uuid.UUID) -> ProposalData:
        proposal = self._repo.get_proposal(workspace_id, proposal_id)
        if proposal is None:
            raise NotFoundError(f"no proposal {proposal_id}")
        return proposal

    def add_proposal_evidence(
        self, workspace_id: uuid.UUID, proposal_id: uuid.UUID, ref: str
    ) -> ProposalData:
        """Record one more source (such as a run) for an open proposal, once."""
        return self._repo.add_proposal_evidence(workspace_id, proposal_id, ref, now=self._now())

    def decide_proposal(
        self,
        workspace_id: uuid.UUID,
        proposal_id: uuid.UUID,
        *,
        decider: str,
        accept: bool,
        reason: str | None = None,
        target_key: str | None = None,
        inverse: bool | None = None,
    ) -> ProposalDecisionOutcome:
        """Accept (asserting the fact, or making the link) or reject a proposal, once.

        ``target_key`` and ``inverse`` accept a link, but as this instead.

        The decider must not be the proposer, except that a person decides what
        their agent proposed; rejection needs a reason.
        Who is no person decides through :mod:`scf_world.auto_accept` only.
        """
        self._repo.lock_names(workspace_id)
        proposal = self.get_proposal(workspace_id, proposal_id)
        if proposal.status is not ProposalStatus.PROPOSED:
            raise ConflictError(f"proposal {proposal_id} was already decided")
        if decider == proposal.proposer and proposal.proposer_kind is not SourceKind.AGENT:
            raise ForbiddenError("the proposer cannot decide their own proposal")
        now = self._now()
        fact: FactData | None = None
        assert_result: AssertResult | None = None
        link: WorldPhraseLink | WorldTableLink | None = None
        accepted_as: dict[str, Any] | None = None
        if proposal.kind != "link" and (target_key is not None or inverse is not None):
            raise WorldValidationError("only a link can be accepted as something else")
        if not accept and not reason:
            raise WorldValidationError("rejecting a proposal needs a reason")
        if proposal.kind == "link" and proposal.payload.get("kind") in table_links.TABLE_KINDS:
            link = table_links.decide_table(
                self,
                workspace_id,
                proposal,
                decider=decider,
                accept=accept,
                target_key=target_key,
            )
            if link is not None and target_key not in (None, proposal.payload["target_key"]):
                accepted_as = {"target_key": target_key}
        elif proposal.kind == "link":
            link = linking.decide(
                self,
                workspace_id,
                proposal,
                decider=decider,
                accept=accept,
                target_key=target_key,
                inverse=inverse,
            )
            if link is not None and (link.target_key, link.inverse) != (
                proposal.payload.get("target_key"),
                bool(proposal.payload.get("inverse")),
            ):
                accepted_as = {"target_key": link.target_key, "inverse": link.inverse}
        elif proposal.kind == "withdraw":
            wrong = self.get_fact(workspace_id, proposal.fact_id) if proposal.fact_id else None
            if accept and wrong is not None and wrong.is_live:
                self.retract(workspace_id, wrong.id, actor=decider)
        elif proposal.kind == "vocabulary":
            link = linking.decide_vocabulary(
                self, workspace_id, proposal, decider=decider, accept=accept
            )
        elif proposal.kind == "merge":
            duplicates.decide(self, workspace_id, proposal, decider=decider, accept=accept)
        elif accept:
            statement_payload = proposal.payload.get("statement")
            if not isinstance(statement_payload, Mapping):
                raise WorldValidationError("proposal payload carries no statement")
            assert_result = self.assert_input(
                workspace_id,
                StatementInput.from_payload(statement_payload),
                source_kind=proposal.proposer_kind,
                actor=proposal.proposer,
                proposal_id=proposal.id,
            )
            fact = assert_result.fact
            quoted = proposal.payload.get("evidence")
            if isinstance(quoted, Mapping):
                self._repo.insert_evidence(
                    workspace_id,
                    fact_id=fact.id,
                    source_ref=quoted["source_ref"],
                    document_id=uuid.UUID(quoted["document_id"]),
                    chunk_index=0,
                    quote=quoted["quote"],
                    start_offset=quoted["start_offset"],
                    end_offset=quoted["end_offset"],
                    doc_time=None,
                    now=now,
                )
        decided = self._repo.decide_proposal(
            workspace_id,
            proposal_id,
            accept=accept,
            decided_by=decider,
            reason=reason,
            fact_id=fact.id if fact is not None else proposal.fact_id,
            now=now,
            accepted_as=accepted_as,
        )
        if not by_policy(decider):
            auto_accept.decided_by_person(self, workspace_id, decided)
        return ProposalDecisionOutcome(proposal=decided, fact=fact, result=assert_result, link=link)

    # --- extraction ----------------------------------------------------- #

    def ingest(
        self,
        workspace_id: uuid.UUID,
        *,
        source_ref: str,
        title: str,
        text: str,
        doc_time: datetime | None = None,
        actor: str,
        batch_chars: int = INGEST_BATCH_CHARS,
    ) -> IngestResult:
        """Extract facts from a document through the workspace model.

        Refuses (never fakes) when no model client is configured. Each
        chunk fails independently: a failed model call becomes a
        ``chunk_unextracted`` drop and the remaining chunks continue.

        Paragraphs go to the model in batches of up to ``batch_chars``
        characters; ``chunks`` in the result counts those batches (model calls).
        """
        if self._model_client is None:
            raise ModelNotConfiguredError(
                "no model client is configured for world-model extraction; "
                "configure a workspace model provider to ingest documents"
            )
        client = self._model_client
        tokens = {"input": 0, "output": 0}

        def complete(request: ModelRequest) -> ModelResponse:
            response = client.complete(request)
            if response.usage is not None:
                tokens["input"] += response.usage.input_tokens
                tokens["output"] += response.usage.output_tokens
            return response

        # Masked whole, before any cut, so quotes are verbatim in the text as it is kept.
        text = self._repo.removals(workspace_id).mask(redact_secrets(text))
        dated = given_document_date(doc_time) if doc_time else find_document_date(text)
        pages = split_pages(source_ref, text, batch_chars)
        reading = read_pages(
            pages,
            title=redact_secrets(title),
            doc_head=text[:1500],
            complete=complete,
            model=self._model,
            document_date=dated,
        )
        # Only now, so that no other reader waits for this one's model calls.
        self._repo.lock_names(workspace_id)
        session = self._repo.session
        document = WorldDocument(
            workspace_id=workspace_id,
            source_ref=source_ref,
            version=latest_version(session, workspace_id, source_ref) + 1,
            content_hash=content_hash(text),
            text=text,
            **document_date_columns(dated),
            status="done",
            attempts=1,
            pages=len(pages),
            facts=len(reading.statements),
            drops=len(reading.drops),
            model=self._model or None,
            input_tokens=tokens["input"],
            output_tokens=tokens["output"],
        )
        session.add(document)
        session.flush()
        result = self._store_reading(
            workspace_id,
            reading,
            source_ref=source_ref,
            actor=actor,
            document_id=document.id,
        )
        if DropReason.CHUNK_UNEXTRACTED.value not in result.drops_by_reason:
            result = self._withdraw_unstated(workspace_id, source_ref, result)
        linking.refresh_links(self, workspace_id)
        prune_versions(
            session,
            WorldDocument.workspace_id == workspace_id,
            WorldDocument.source_ref == source_ref,
            keep=VERSIONS_KEPT,
        )
        return result

    def store_reading(
        self,
        workspace_id: uuid.UUID,
        reading: Reading,
        *,
        source_ref: str,
        actor: str,
        document_id: uuid.UUID,
    ) -> IngestResult:
        """Record what a document read in the background states, once it is ``done``.

        Unlike :meth:`ingest`, it ends no fact that something new contradicts: nobody chose
        to read this document, so that is left for the rules and people. It does withdraw
        the facts that only its version before this one stated (#761).
        """
        result = self._store_reading(
            workspace_id, reading, source_ref=source_ref, actor=actor, document_id=document_id
        )
        return self._withdraw_unstated(workspace_id, source_ref, result)

    def _withdraw_unstated(
        self, workspace_id: uuid.UUID, source_ref: str, result: IngestResult
    ) -> IngestResult:
        gone = self.withdraw_read_from(workspace_id, source_ref, reason=InvalidatedReason.UNSTATED)
        return replace(result, facts_withdrawn=len(gone))

    def withdraw_read_from(
        self, workspace_id: uuid.UUID, source_ref: str, *, reason: InvalidatedReason
    ) -> list[FactData]:
        """Withdraw what was read from a document and no document states any more.

        It asks whether a quote is still there, not whether a model repeats the fact. As
        ``unstated``, a fact that has an end stays: that is history, not a mistake.
        """
        self._repo.lock_names(workspace_id)
        now = self._now()
        relations = self._relations_map(workspace_id)
        withdrawn: list[FactData] = []
        while True:
            facts = self._repo.facts_read_from(workspace_id, source_ref)
            if reason is InvalidatedReason.UNSTATED:
                facts = [fact for fact in facts if fact.valid_to is None]
            quotes = {
                fact_id: {row.quote for row in rows}
                for fact_id, rows in self._repo.evidence_for(
                    workspace_id, [fact.id for fact in facts]
                ).items()
            }
            stated = is_stated(
                self._repo.session, workspace_id, {q for of in quotes.values() for q in of}
            )
            gone = [fact for fact in facts if stated.isdisjoint(quotes[fact.id])]
            if not gone:
                break
            for fact in gone:
                self._repo.invalidate_fact(workspace_id, fact.id, reason=reason, now=now)
            withdrawn += gone
            # May open a fact again that one of these had ended, so look once more.
            for key in sorted({fact.predicate_key for fact in gone if fact.predicate_key}):
                self._close_after(workspace_id, relations.get(key), now=now)
        if withdrawn:
            linking.withdraw_unlinked(self, workspace_id, now=now)
            derived, *_ = self._consequences(workspace_id, now=now)
            self._withdraw_unfounded(workspace_id, derived, now=now)
        return withdrawn

    def assert_again(
        self, workspace_id: uuid.UUID, source_ref: str, *, since: datetime
    ) -> list[FactData]:
        """State again, as new facts, what was withdrawn when a document was deleted.

        All but what has been removed for good since.
        """
        self._repo.lock_names(workspace_id)
        now = self._now()
        relations = self._relations_map(workspace_id)
        old = self._repo.facts_withdrawn_with(workspace_id, source_ref, since=since)
        quotes = self._repo.evidence_for(workspace_id, [fact.id for fact in old])
        returned: list[FactData] = []
        for fact in old:
            statement = fact.to_statement()
            if fact.end_derived:  # the rules decide anew
                statement = replace(statement, valid_to=WorldBound.unknown(), end_derived=False)
            if fact.predicate_key is not None and fact.predicate_key not in relations:
                statement = replace(statement, predicate_key=None, layer=Layer.OPEN)
            try:
                again, created = self._repo.insert_fact(
                    workspace_id,
                    statement,
                    source_kind=fact.source_kind,
                    actor=fact.actor,
                    proposal_id=fact.proposal_id,
                    supersedes_id=fact.id,
                    now=now,
                )
            except RemovedError:
                continue
            self._copy_evidence(workspace_id, quotes.get(fact.id, []), again, now=now)
            if created:
                returned.append(again)
        for key in sorted({fact.predicate_key for fact in returned if fact.predicate_key}):
            self._close_after(workspace_id, relations.get(key), now=now)
        return returned

    def _store_reading(
        self,
        workspace_id: uuid.UUID,
        reading: Reading,
        *,
        source_ref: str,
        actor: str,
        document_id: uuid.UUID,
        suggest_unsure: bool = True,
    ) -> IngestResult:
        """Write a reading's drops and facts.

        What a scan says with a word that may have been read wrong is only suggested, unless
        whoever states it vouches for it (``suggest_unsure`` is false).
        """
        self._repo.lock_names(workspace_id)
        now = self._now()
        dated = reading.document_date
        known_on = WorldBound(dated.instant, dated.precision) if dated else WorldBound.unknown()

        stored: list[tuple[uuid.UUID | None, bool]] = []
        facts_created = 0
        repeats = 0
        entities_created = 0
        drops_by_reason: dict[str, int] = {}
        described_lookup: dict[str, EntityData] = {}
        named_lookup: dict[str, EntityData] = {}

        removals = self._repo.removals(workspace_id)

        def drop_removed(index: int) -> None:
            reason = DropReason.REMOVED.value
            drops_by_reason[reason] = drops_by_reason.get(reason, 0) + 1
            self._repo.insert_drop(
                workspace_id,
                source_ref=source_ref,
                chunk_index=index,
                reason=reason,
                item=None,
                now=now,
            )

        for index, drop in reading.drops:
            if removals.found_in(drop.item) or (drop.item and removals.stated_in(drop.item)):
                drop_removed(index)
                continue
            drops_by_reason[drop.reason.value] = drops_by_reason.get(drop.reason.value, 0) + 1
            self._repo.insert_drop(
                workspace_id,
                source_ref=source_ref,
                chunk_index=index,
                reason=drop.reason.value,
                item=drop.item,
                now=now,
            )

        def described_entity(label: str) -> EntityData:
            nonlocal entities_created
            key = normalise_name(label)
            existing = described_lookup.get(key)
            if existing is not None:
                return existing
            created_entity = self._repo.insert_entity(
                workspace_id,
                label=label,
                described=True,
                described_in=source_ref,
                now=now,
            )
            described_lookup[key] = created_entity
            entities_created += 1
            return created_entity

        def named_entity(name: str, evidence: Mapping[str, Any]) -> EntityData:
            nonlocal entities_created
            if name not in named_lookup:
                named_lookup[name], made, _typed = self._recall_or_create(
                    workspace_id,
                    name,
                    type_key=None,
                    source_kind=SourceKind.DOCUMENT,
                    actor=actor,
                    proposal_id=None,
                    evidence=evidence,
                    now=now,
                )
                entities_created += int(made)
            return named_lookup[name]

        # Described things are reused only within their own document:
        # earliest wins (list_entities is creation-ordered), keyed by the
        # exact normalised label so suffix stripping cannot merge
        # "the company" with "the corp".
        # A person may have renamed one since: its old name finds it.
        names = self._names_by_entity(workspace_id, now=now)
        for entity in self._repo.list_entities(workspace_id):
            if entity.described and entity.described_in == source_ref:
                for alias in (entity.label, *names.get(entity.id, [])):
                    described_lookup.setdefault(normalise_name(alias), entity)

        for index, verified in reading.statements:
            # Before any thing is added for it: one whose name was removed stays away too.
            target = verified.object_name or verified.value or ""
            hashes = removals.statement([verified.subject], [verified.phrase], [target])
            for name, kind in (
                (verified.subject, verified.subject_kind),
                (verified.object_name, verified.object_kind),
            ):
                if name is not None and kind != "described":
                    hashes += removals.statement([name], [KNOWN_AS_KEY], [name])
            if removals.refuses(hashes) or any(
                REMOVED_TEXT in part for part in (verified.subject, verified.phrase, target)
            ):
                drop_removed(index)
                stored.append((None, False))
                continue
            evidence: dict[str, Any] = {
                "source_ref": source_ref,
                "chunk_index": index,
                "quote": verified.quote,
                "start_offset": verified.start_offset,
                "end_offset": verified.end_offset,
                "doc_time": dated.instant if dated else None,
                "document_id": document_id,
            }
            if suggest_unsure and UNSURE in verified.quote:
                self._suggest_unsure(workspace_id, verified, evidence, actor=actor)
                stored.append((None, False))
                continue
            if verified.subject_kind == "described":
                subject = described_entity(verified.subject)
            else:
                subject = named_entity(verified.subject, evidence)

            target_thing: EntityData | None = None
            if verified.object_name is not None and verified.object_kind == "described":
                target_thing = described_entity(verified.object_name)
            elif verified.object_name is not None:
                target_thing = named_entity(verified.object_name, evidence)

            # In the document's own words: its link says what they mean here (#762).
            statement = Statement(
                subject_id=subject.id,
                phrase=verified.phrase,
                predicate_key=None,
                object_id=target_thing.id if target_thing is not None else None,
                value=verified.value,
                layer=Layer.OPEN,
                mood=verified.mood,
                qualifiers=dict(verified.qualifiers),
                valid_from=verified.valid_from,
                valid_to=verified.valid_to,
            ).known_true_on(known_on)
            try:
                fact, created = self._repo.insert_fact(
                    workspace_id,
                    statement,
                    source_kind=SourceKind.DOCUMENT,
                    actor=actor,
                    now=now,
                )
            except RemovedError:  # under another of its things' names
                drop_removed(index)
                stored.append((None, False))
                continue
            if not created:
                fact = self._known_since(workspace_id, fact, statement.known_on, now=now)
            self._repo.insert_evidence(workspace_id, fact_id=fact.id, now=now, **evidence)
            for thing, name in ((subject, verified.subject), (target_thing, verified.object_name)):
                if thing is None or thing.described or name is None:
                    continue
                for other in other_names(verified.quote, name):
                    if removals.refuses(removals.statement([name], [KNOWN_AS_KEY], [other])):
                        continue
                    duplicates.learn_name(
                        self, workspace_id, thing, other, fact=fact, evidence=evidence, now=now
                    )
            stored.append((fact.id, created))
            if created:
                facts_created += 1
            else:
                repeats += 1

        return IngestResult(
            chunks=reading.pages,
            facts_created=facts_created,
            duplicates=repeats,
            entities_created=entities_created,
            drops=sum(drops_by_reason.values()),
            drops_by_reason=drops_by_reason,
            fact_ids=tuple(fact_id for fact_id, _ in stored if fact_id is not None),
            document_id=document_id,
            stored=tuple(stored),
        )

    def _suggest_unsure(
        self,
        workspace_id: uuid.UUID,
        verified: VerifiedStatement,
        evidence: Mapping[str, Any],
        *,
        actor: str,
    ) -> None:
        """Suggest what an unclear scan states, for a person to compare with it (#785)."""

        def sure(text: str | None) -> str | None:
            return text.replace(UNSURE, "") if text is not None else None

        inp = StatementInput(
            phrase=sure(verified.phrase) or "",
            subject_name=sure(verified.subject),
            object_name=sure(verified.object_name),
            value=sure(verified.value),
            mood=verified.mood,
            valid_from_text=bound_text(verified.valid_from),
            valid_to_text=bound_text(verified.valid_to),
        )
        if self._repo.was_proposed(workspace_id, inp.identity()):
            return  # another version of the document says it again, or a person decided on it
        with contextlib.suppress(RemovedError):
            self.create_proposal(
                workspace_id,
                inp,
                proposer_kind=SourceKind.DOCUMENT,
                proposer=actor,
                rationale=f"“{verified.quote}”: {UNSURE} follows a word that may be read wrong",
                evidence={
                    "quote": verified.quote,
                    "start_offset": verified.start_offset,
                    "end_offset": verified.end_offset,
                    "source_ref": evidence["source_ref"],
                    "document_id": str(evidence["document_id"]),
                },
            )

    def _known_since(
        self, workspace_id: uuid.UUID, fact: FactData, day: WorldBound, *, now: datetime
    ) -> FactData:
        """``fact``, or its copy known true on ``day`` when a document of an earlier date
        states it too."""
        if fact.known_on is None or day.instant is None or fact.known_on <= day.instant:
            return fact
        return self._known_from(workspace_id, fact, day, now=now)

    def _known_from(
        self, workspace_id: uuid.UUID, fact: FactData, day: WorldBound, *, now: datetime
    ) -> FactData:
        """A copy of ``fact`` that is known true on ``day``, in its place."""
        return self._replace_fact(
            workspace_id, fact, replace(fact.to_statement(), known_on=day), now=now
        )

    def _replace_fact(
        self, workspace_id: uuid.UUID, fact: FactData, statement: Statement, *, now: datetime
    ) -> FactData:
        """``statement`` in the place of ``fact``, with its quotes and links."""
        quotes = self._repo.evidence_for(workspace_id, [fact.id]).get(fact.id, [])
        self._repo.invalidate_fact(
            workspace_id, fact.id, reason=InvalidatedReason.SUPERSEDED, now=now
        )
        restated, _ = self._repo.insert_fact(
            workspace_id,
            statement,
            source_kind=fact.source_kind,
            actor=fact.actor,
            proposal_id=fact.proposal_id,
            supersedes_id=fact.id,
            now=now,
            copied=True,
        )
        self._copy_evidence(workspace_id, quotes, restated, now=now)
        self._repo.carry_fact_links(workspace_id, fact.id, restated.id, now=now)
        return restated

    # --- reasoning and conflicts ---------------------------------------- #

    def _consequences(
        self, workspace_id: uuid.UUID, *, now: datetime
    ) -> tuple[list[DerivedFact], list[Violation], list[str]]:
        """What the rules say of the asserted typed facts, with merged things as one."""
        asserted = self._repo.group_facts(workspace_id, as_of=now, layer=Layer.TYPED)
        return _derive_pure(
            self._merged_view(workspace_id, asserted, as_of=now),
            self.list_relations(workspace_id),
        )

    def _withdraw_unfounded(
        self, workspace_id: uuid.UUID, derived: Sequence[DerivedFact], *, now: datetime
    ) -> int:
        """Invalidate the live derived facts that are not among ``derived``.

        What people's rules gave goes with any fact it rests on; the rest of it is for the
        next :meth:`derive`, which runs those rules again.
        """
        wanted = {_derived_key(item.to_statement()) for item in derived}
        live = self._repo.group_facts(workspace_id, as_of=now, layer=Layer.DERIVED)
        proofs = self._repo.derivations_for(workspace_id, [fact.id for fact in live])
        by_rule = {
            fact.id: proofs[fact.id][0].premise_ids
            for fact in live
            if fact.id in proofs and proofs[fact.id][0].rule.startswith(rules.PREFIX)
        }
        gone = {
            fact.id
            for fact in live
            if fact.id not in by_rule and (fact.dedup_key, fact.known_on) not in wanted
        }
        rests_on = {premise for made in by_rule.values() for premise in made}
        dead = (rests_on - self._repo.live_ids(workspace_id)) | gone
        while more := {f for f, made in by_rule.items() if f not in dead and dead & set(made)}:
            gone |= more
            dead |= more
        for fact_id in sorted(gone, key=str):
            self._repo.invalidate_fact(
                workspace_id, fact_id, reason=InvalidatedReason.UNDERIVED, now=now
            )
        return len(gone)

    def derive(self, workspace_id: uuid.UUID, *, actor: str) -> DeriveResult:
        """Rebuild the derived layer from the asserted typed facts, people's rules included.

        New consequences are inserted with proofs; live derived facts no
        longer entailed are invalidated as ``underived``. A second run over
        an unchanged base changes nothing.

        Others can write while it is worked out. What then rests on a fact that went is
        left out; the change itself has the next refresh put the rest right. When a rule
        changed, all that the rules give waits for that: its words may have been removed, and
        others may have read what it gave.
        """
        now = self._now()
        derived, violations, capped = self._consequences(workspace_id, now=now)
        run = rules.apply_rules(self, workspace_id, derived, now=now)
        self._repo.lock_names(workspace_id)
        now = self._now()
        rules_changed = rules.versions_now(self, workspace_id) != run.versions
        if rules_changed:
            run = rules.RuleRun()
        else:
            rules.keep_problems(self, workspace_id, run.problems)
        founded = self._repo.live_ids(workspace_id)
        kept: list[DerivedFact] = []
        for item in (*derived, *run.derived):  # premises come before what follows from them
            if founded.issuperset(item.premise_ids):
                founded.add(item.id)
                kept.append(item)
        derived = [item for item in kept if not item.rule.startswith(rules.PREFIX)]
        invalidated = self._withdraw_unfounded(workspace_id, derived, now=now)
        existing = self._repo.group_facts(workspace_id, as_of=now, layer=Layer.DERIVED)
        proofs = self._repo.derivations_for(workspace_id, [fact.id for fact in existing])
        derived = kept

        wanted = {_derived_key(item.to_statement()): item for item in derived}
        existing_by_key = {(fact.dedup_key, fact.known_on): fact for fact in existing}
        real_ids: dict[uuid.UUID, uuid.UUID] = {}
        for key, item in wanted.items():
            live = existing_by_key.get(key)
            if live is not None:
                real_ids[item.id] = live.id
        for key, fact in list(existing_by_key.items()):
            rule = proofs[fact.id][0].rule if fact.id in proofs else ""
            # What a rule gave that could not run this time stays while its facts do.
            if (
                rule.startswith(rules.PREFIX)
                and not rules_changed
                and key not in wanted
                and rule.removeprefix(rules.PREFIX) not in run.problems
            ):
                self._repo.invalidate_fact(
                    workspace_id, fact.id, reason=InvalidatedReason.UNDERIVED, now=now
                )
                invalidated += 1

        created = 0
        refused: set[uuid.UUID] = set()
        for item in derived:  # depth order: premises precede consequences
            key = _derived_key(item.to_statement())
            old = existing_by_key.get(key)
            if old is not None:
                if not item.rule.startswith(rules.PREFIX):
                    continue
                proof = proofs[old.id][0]
                rests_on = {real_ids.get(premise, premise) for premise in item.premise_ids}
                if (proof.rule, set(proof.premise_ids)) == (item.rule, rests_on):
                    continue
                # It says the same, but of other facts: a new one with its own proof.
                self._repo.invalidate_fact(
                    workspace_id, old.id, reason=InvalidatedReason.UNDERIVED, now=now
                )
                invalidated += 1
            try:
                if not refused.isdisjoint(item.premise_ids):
                    raise RemovedError("it follows from a fact that was removed")
                fact, _ = self._repo.insert_fact(
                    workspace_id,
                    item.to_statement(),
                    source_kind=SourceKind.RULE,
                    actor=actor,
                    now=now,
                )
            except RemovedError:
                refused.add(item.id)
                continue
            real_ids[item.id] = fact.id
            premises = [real_ids.get(premise, premise) for premise in item.premise_ids]
            self._repo.insert_derivation(
                workspace_id,
                fact_id=fact.id,
                rule=item.rule,
                premise_ids=premises,
                now=now,
            )
            created += 1

        return DeriveResult(
            created=created,
            invalidated=invalidated,
            capped=(*capped, *(f"{rules.PREFIX}{key}" for key in sorted(run.problems))),
            violations=tuple(violations),
        )

    def conflicts(
        self,
        workspace_id: uuid.UUID,
        *,
        at: datetime | None = None,
        as_of: datetime | None = None,
        entity_ids: Sequence[uuid.UUID] | None = None,
        relation: str | None = None,
    ) -> list[Conflict]:
        """What can't all be true, but for what a person dismissed; a plan never counts.

        Overlapping values, successions without an order, what the vocabulary rules out, and
        stated facts against worked-out ones.

        With ``entity_ids``, only facts touching those entities (merge
        closures included, as subject or object) are considered, so a
        caller assembling context for a few entities does not pay for a
        whole-workspace derivation. With ``relation``, only facts of that
        relation, and of those whose consequences are its facts. The default
        considers every fact. ``as_of`` gives the conflicts known then.
        """
        now = ensure_utc(as_of) if as_of is not None else self._now()
        at_moment = ensure_utc(at) if at is not None else now
        relations = self._relations_map(workspace_id)
        keys = None if relation is None else _leading_to(relation, relations)

        merge_map = self._merge_map(workspace_id, as_of=now)

        if entity_ids is not None:
            if not entity_ids:
                return []
            closure: set[uuid.UUID] = set()
            for entity_id in entity_ids:
                closure.update(self._closure_ids(self._resolve_id(entity_id, merge_map), merge_map))
            closure_ids = sorted(closure, key=str)

            def _touching(facts: list[FactData], more: list[FactData]) -> list[FactData]:
                by_id = {fact.id: fact for fact in facts}
                for fact in more:
                    by_id.setdefault(fact.id, fact)
                return sorted(by_id.values(), key=lambda f: (f.recorded_at, str(f.id)))

            holding = _touching(
                self._repo.query_facts(
                    workspace_id, at=at_moment, as_of=now, subject_ids=closure_ids
                ),
                self._repo.query_facts(
                    workspace_id, at=at_moment, as_of=now, object_ids=closure_ids
                ),
            )
            held_all = _touching(
                self._repo.group_facts(workspace_id, as_of=now, subject_ids=closure_ids),
                self._repo.group_facts(workspace_id, as_of=now, object_ids=closure_ids),
            )
        else:
            holding = self._repo.query_facts(
                workspace_id, at=at_moment, as_of=now, predicate_keys=keys
            )
            held_all = self._repo.group_facts(workspace_id, as_of=now, predicate_keys=keys)
        held_all = [known_by(fact, now) for fact in held_all]
        merged = self._merged_view(
            workspace_id, [known_by(fact, now) for fact in holding], as_of=now
        )
        held = self._merged_view(
            workspace_id,
            [fact for fact in held_all if fact.layer is not Layer.DERIVED],
            as_of=now,
        )
        _, violations, _ = _derive_pure(
            [fact for fact in held if fact.layer is Layer.TYPED], list(relations.values())
        )
        found = contradictions(
            held,
            relations,
            ruled_out=[
                *functional_conflicts(merged, relations),
                *self._ruled_out(workspace_id, merged, relations, as_of=now),
            ],
            violations=violations,
        )
        dismissed = self._repo.dismissed_conflicts(workspace_id)
        found = [conflict for conflict in found if conflict.key not in dismissed]
        return found

    def dismiss_conflict(
        self, workspace_id: uuid.UUID, key: str, *, actor: str, at: datetime | None = None
    ) -> Conflict:
        """Leave a contradiction be, until its facts change: then it has another key."""
        conflict = next((c for c in self.conflicts(workspace_id, at=at) if c.key == key), None)
        if conflict is None:
            raise NotFoundError("no such contradiction any more")
        self._repo.dismiss_conflict(workspace_id, key, decided_by=actor)
        return conflict

    def refresh(self, workspace_id: uuid.UUID) -> DeriveResult:
        """Bring what follows from the facts up to date: links, ends, then the rules.

        Repeating it changes nothing. Whoever has other writers commits after :meth:`settle`,
        as that keeps them waiting.
        """
        self.settle(workspace_id)
        return self.derive(workspace_id, actor=REFRESH_ACTOR)

    def settle(self, workspace_id: uuid.UUID) -> None:
        """The part of :meth:`refresh` before the rules: links and ends."""
        linking.refresh_links(self, workspace_id)
        self._close_all(workspace_id, now=self._now())

    def _ruled_out(
        self,
        workspace_id: uuid.UUID,
        merged: Sequence[FactData],
        relations: Mapping[str, RelationDef],
        *,
        as_of: datetime,
    ) -> list[Conflict]:
        """What the vocabulary rules out among ``merged``, by what each thing was then."""
        return structural_conflicts(
            merged,
            relations,
            self._classes_map(workspace_id),
            kinds={
                thing_id: thing.type_key
                for thing_id, thing in self.things_in(workspace_id, merged, as_of=as_of).items()
            },
            said=linking.kinds_said(self, workspace_id, merged),
        )

    def disputed_facts(
        self, workspace_id: uuid.UUID, *, at: datetime, as_of: datetime
    ) -> set[uuid.UUID]:
        """Every fact of the workspace that is in a conflict: the facts :meth:`conflicts` names.

        A conflict is about one relation that allows one value, or that rules something out: a
        kind of thing at either end, a thing with itself, or both ways at once. So those are
        looked at one after the other. Only "is a" facts can also contradict in a document's
        own words, without a relation. A rule that adds another kind of conflict has to be
        added here.

        shortcut: holds the facts of one such relation, or all "is a" facts, in memory at a
        time; by subject once one of them has hundreds of thousands.
        """
        relations = self._relations_map(workspace_id)
        found = [
            conflict
            for relation in relations.values()
            if _can_conflict(relation)
            for conflict in self.conflicts(workspace_id, at=at, as_of=as_of, relation=relation.key)
        ]
        phrases = [p for p in self._repo.phrases_used(workspace_id) if normalise_phrase(p) in IS_A]
        kinds = self._repo.query_facts(workspace_id, at=at, as_of=as_of, phrases=phrases)
        merged = self._merged_view(
            workspace_id, [known_by(fact, as_of) for fact in kinds], as_of=as_of
        )
        dismissed = self._repo.dismissed_conflicts(workspace_id)
        found += [
            conflict
            for conflict in self._ruled_out(workspace_id, merged, relations, as_of=as_of)
            if conflict.key not in dismissed
        ]
        return {fact_id for conflict in found for fact_id in conflict.fact_ids}

    # --- decisions -------------------------------------------------------- #

    def record_decision(
        self,
        workspace_id: uuid.UUID,
        *,
        title: str,
        outcome: str = "",
        actor: str,
        fact_ids: Sequence[uuid.UUID],
        links: Mapping[str, Any] | None = None,
        as_of: datetime | None = None,
        at: datetime | None = None,
        key: str | None = None,
    ) -> DecisionData:
        """Record a decision. One with a ``key`` that is recorded already is left as it is."""
        now = self._now()
        found = self._repo.facts_by_ids(workspace_id, list(fact_ids))
        missing = [str(fact_id) for fact_id in fact_ids if fact_id not in found]
        if missing:
            raise NotFoundError(f"no fact(s) {', '.join(missing)}")
        try:
            with self.session.begin_nested():
                return self._repo.insert_decision(
                    workspace_id,
                    title=title,
                    outcome=outcome,
                    actor=actor,
                    as_of=ensure_utc(as_of) if as_of is not None else now,
                    at=ensure_utc(at) if at is not None else now,
                    fact_ids=list(fact_ids),
                    links=dict(links or {}),
                    now=now,
                    key=key,
                )
        except IntegrityError:
            earlier = self._repo.decisions_about(workspace_id, key) if key is not None else []
            for decision in earlier:
                if decision.key == key:
                    return decision
            raise

    def get_decision(self, workspace_id: uuid.UUID, decision_id: uuid.UUID) -> DecisionData:
        decision = self._repo.get_decision(workspace_id, decision_id)
        if decision is None:
            raise NotFoundError(f"no decision {decision_id}")
        return decision

    def decision_drift(self, workspace_id: uuid.UUID, decision_id: uuid.UUID) -> DriftReport:
        decision = self.get_decision(workspace_id, decision_id)
        rows = self._repo.facts_by_ids(workspace_id, list(decision.fact_ids))
        ordered = [rows[fact_id] for fact_id in decision.fact_ids if fact_id in rows]
        successors = self._repo.successors(workspace_id, list(decision.fact_ids))
        live_successors: dict[uuid.UUID, uuid.UUID] = {}
        same: set[uuid.UUID] = set()
        for old_id, new_id in successors.items():
            successor = self._repo.get_fact(workspace_id, new_id)
            if successor is None:
                live_successors[old_id] = new_id
            else:
                live = self._live_version(workspace_id, successor)
                live_successors[old_id] = live.id
                # Its words were only read again, as a value of its relation's type (#769).
                said = replace(live.to_statement(), value_norm=rows[old_id].value_norm)
                if live.is_live and said == rows[old_id].to_statement():
                    same.add(old_id)
        return drift(ordered, live_successors, same=same)

    def changes_behind(
        self, workspace_id: uuid.UUID, decisions: Sequence[DecisionData]
    ) -> dict[uuid.UUID, list[FactChange]]:
        """Per decision, the facts it rested on that no longer say what they said (#775)."""
        now = self._now()
        rows = self._repo.facts_by_ids(
            workspace_id, list({fact_id for d in decisions for fact_id in d.fact_ids})
        )
        standing: dict[uuid.UUID, FactData | None] = {
            fact_id: self._standing(workspace_id, fact, now=now)
            for fact_id, fact in rows.items()
            if fact.invalidated_at is not None or fact.valid_to is not None
        }
        merge_map = self._merge_map(workspace_id, as_of=now) if standing else {}

        def merged(fact: FactData) -> FactData:
            end = fact.object_id
            return replace(
                fact,
                subject_id=self._resolve_id(fact.subject_id, merge_map),
                object_id=self._resolve_id(end, merge_map) if end is not None else None,
            )

        out: dict[uuid.UUID, list[FactChange]] = {}
        for decision in decisions:
            for fact_id in decision.fact_ids:
                if fact_id not in standing:
                    continue
                was, stands = rows[fact_id], standing[fact_id]
                if stands is None:
                    since = was.invalidated_at or now
                elif says_otherwise(merged(was), merged(stands)):
                    since = stands.recorded_at
                elif holds_at(was, decision.at) and not holds_at(stands, now):
                    since = stands.valid_to or now
                else:
                    continue
                out.setdefault(decision.id, []).append(
                    FactChange(was=was, now=stands, since=ensure_utc(since))
                )
        return out

    def _standing(
        self, workspace_id: uuid.UUID, fact: FactData, *, now: datetime
    ) -> FactData | None:
        """What stands where ``fact`` stood: a new version of it, or its one-value successor."""
        live: FactData | None = self._live_version(workspace_id, fact)
        if live is not None and live.invalidated_at is not None:
            # Withdrawn, and perhaps stated again since: that is a row of its own.
            live = None if live.removed_at else self._repo.live_twin(workspace_id, live)
        if live is None or holds_at(live, now) or live.predicate_key is None:
            return live
        relation = self.get_relation(workspace_id, live.predicate_key)
        if relation is None or not relation.functional or live.mood is not None:
            return live
        holding = self.query_facts(
            workspace_id, subject=live.subject_id, predicate=live.predicate_key, at=now
        )
        return next((other for other in holding if other.mood is None), live)


__all__ = [
    "AssertResult",
    "ChangeEvent",
    "Clock",
    "DeriveResult",
    "EntityHit",
    "EntityProfile",
    "IngestResult",
    "PathResult",
    "PathStep",
    "ProposalDecisionOutcome",
    "StatementInput",
    "WorldModelService",
]
