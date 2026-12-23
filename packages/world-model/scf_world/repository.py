"""The world model's only SQL: workspace-scoped reads and appends.

Holds the single SQL rendering of each time predicate (``_holds_at_sql`` /
``_held_at_sql``; the Python renderings live in :mod:`scf_world.time`).
Append-only discipline is structural here: ``world_fact`` can be inserted
and tombstoned (:meth:`invalidate_fact`) but never otherwise updated or
deleted, and evidence, drops, derivations and decisions expose insert-only
paths — mirroring the Postgres triggers that enforce the same on the
production lane. Every method scopes by ``workspace_id``; callers own the
transaction (methods flush, never commit).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal, NamedTuple, cast

from sqlalchemy import (
    Select,
    Uuid,
    and_,
    case,
    delete,
    exists,
    func,
    literal,
    or_,
    select,
    union_all,
    update,
)
from sqlalchemy import cast as sql_cast
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import InstrumentedAttribute, Session, aliased
from sqlalchemy.sql.elements import ColumnElement

from scf_contracts.redaction import REDACTED, redact_secrets
from scf_db.models.world import (
    WorldCheck,
    WorldClass,
    WorldDecision,
    WorldDerivation,
    WorldEntity,
    WorldEntityMerge,
    WorldEntityPast,
    WorldEvidence,
    WorldExtractionDrop,
    WorldFact,
    WorldFactFeedback,
    WorldFactLink,
    WorldPhraseLink,
    WorldProposal,
    WorldRelation,
    WorldRemoval,
)
from scf_knowledge.removed import RemovalKey, Removals
from scf_world.checking import DOUBTFUL
from scf_world.governance import POLICY
from scf_world.jobs import note_change
from scf_world.ledger import (
    KNOWN_AS_KEY,
    ClassDef,
    ConflictError,
    DecisionData,
    EntityData,
    EvidenceData,
    FactData,
    FeedbackData,
    FeedbackOutcome,
    InvalidatedReason,
    Layer,
    MergeData,
    Mood,
    NotFoundError,
    ProposalData,
    ProposalStatus,
    RelationDef,
    RelationKind,
    RemovedError,
    SourceKind,
    Statement,
    dedup_key,
    known_by,
)
from scf_world.time import Precision, ensure_utc
from scf_world.values import ValueType


@dataclass(frozen=True)
class DerivationRecord:
    """One stored proof row (rule + premises) for a derived fact."""

    fact_id: uuid.UUID
    rule: str
    premise_ids: tuple[uuid.UUID, ...]


@dataclass(frozen=True)
class DropData:
    """One thing read in a document and thrown out."""

    id: uuid.UUID
    source_ref: str
    chunk_index: int
    reason: str
    item: Mapping[str, Any] | None
    created_at: datetime


def _masked(value: Any) -> Any:
    """``value`` as it may be stored: credentials masked as the knowledge index masks them.

    In a mapping, also the value of a key that names a credential.
    """
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, Mapping):
        return {
            key: REDACTED
            if item is not None and redact_secrets(f"{key}=x") != f"{key}=x"
            else _masked(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_masked(item) for item in value]
    return value


class Link(NamedTuple):
    """A fact between two things, as a step of a path."""

    fact_id: uuid.UUID
    subject_id: uuid.UUID
    phrase: str
    predicate_key: str | None
    object_id: uuid.UUID


def _holds_at_sql(at: datetime) -> ColumnElement[bool]:
    """SQL rendering of :func:`scf_world.time.holds_at` (the only one)."""
    moment = ensure_utc(at)
    return and_(
        or_(WorldFact.valid_from.is_(None), WorldFact.valid_from <= moment),
        or_(
            WorldFact.valid_from.is_not(None),
            WorldFact.known_on.is_(None),
            WorldFact.known_on <= moment,
        ),
        or_(WorldFact.valid_to.is_(None), WorldFact.valid_to > moment),
    )


def _held_at_sql(as_of: datetime) -> ColumnElement[bool]:
    """SQL rendering of :func:`scf_world.time.held_at` (the only one)."""
    moment = ensure_utc(as_of)
    return and_(
        WorldFact.created_at <= moment,
        or_(WorldFact.invalidated_at.is_(None), WorldFact.invalidated_at > moment),
    )


def _shown_sql(as_of: datetime | None = None) -> ColumnElement[bool]:
    """Leaves out a fact in a document's own words while the one it gave in the vocabulary's
    words is held: at ``as_of``, or now (#762)."""
    typed = aliased(WorldFact)
    held: list[ColumnElement[bool]] = [typed.invalidated_at.is_(None)]
    if as_of is not None:
        moment = ensure_utc(as_of)
        held = [
            typed.created_at <= moment,
            or_(typed.invalidated_at.is_(None), typed.invalidated_at > moment),
        ]
    return ~exists(
        select(WorldFactLink.id)
        .join(typed, typed.id == WorldFactLink.typed_fact_id)
        .where(WorldFactLink.open_fact_id == WorldFact.id, *held)
    )


def _doubtful_sql() -> ColumnElement[bool]:
    """Stated facts recorded with little confidence, that no person said are right; one that
    was worked out rests on others."""
    confirmed = select(
        sql_cast(func.replace(WorldCheck.key, "-", ""), Uuid(as_uuid=True))  # as SQLite keeps ids
    ).where(
        WorldCheck.workspace_id == WorldFact.workspace_id,
        WorldCheck.kind == "fact",
        WorldCheck.decided_by.is_not(None),
    )
    return and_(
        WorldFact.confidence < DOUBTFUL,
        WorldFact.layer != Layer.DERIVED.value,
        WorldFact.id.not_in(confirmed),
    )


def _known_after_sql(at: datetime) -> ColumnElement[bool]:
    """Facts first known true after ``at``: whether they were at ``at``, nobody knows."""
    return and_(WorldFact.valid_from.is_(None), WorldFact.known_on > ensure_utc(at))


def _entity_as_of(
    current: InstrumentedAttribute[Any], past: InstrumentedAttribute[Any], as_of: datetime
) -> ColumnElement[Any]:
    """A thing's name or kind as it was at ``as_of``: what it was until the first change
    after that."""
    since = (
        WorldEntityPast.workspace_id == WorldEntity.workspace_id,
        WorldEntityPast.entity_id == WorldEntity.id,
        WorldEntityPast.created_at > as_of,
    )
    until_then = select(past).where(*since).order_by(WorldEntityPast.created_at).limit(1)
    return case(
        (exists().where(*since), until_then.correlate(WorldEntity).scalar_subquery()),
        else_=current,
    )


def _about(entity_ids: Sequence[uuid.UUID]) -> ColumnElement[bool]:
    """A fact with one of ``entity_ids`` at either end."""
    return or_(WorldFact.subject_id.in_(entity_ids), WorldFact.object_id.in_(entity_ids))


def _fact_data(row: WorldFact) -> FactData:
    return FactData(
        id=row.id,
        subject_id=row.subject_id,
        phrase=row.phrase,
        predicate_key=row.predicate_key,
        object_id=row.object_id,
        value=row.value,
        value_norm=row.value_norm,
        layer=Layer(row.layer),
        mood=Mood(row.mood) if row.mood is not None else None,
        qualifiers=dict(row.qualifiers),
        confidence=row.confidence,
        valid_from=ensure_utc(row.valid_from) if row.valid_from else None,
        valid_from_precision=Precision(row.valid_from_precision),
        valid_to=ensure_utc(row.valid_to) if row.valid_to else None,
        valid_to_precision=Precision(row.valid_to_precision),
        end_derived=row.end_derived,
        end_after_period=row.end_after_period,
        source_kind=SourceKind(row.source_kind),
        actor=row.actor,
        proposal_id=row.proposal_id,
        supersedes_id=row.supersedes_id,
        dedup_key=row.dedup_key,
        recorded_at=ensure_utc(row.created_at),
        invalidated_at=ensure_utc(row.invalidated_at) if row.invalidated_at else None,
        invalidated_reason=(
            InvalidatedReason(row.invalidated_reason) if row.invalidated_reason else None
        ),
        removed_at=ensure_utc(row.removed_at) if row.removed_at else None,
        known_on=ensure_utc(row.known_on) if row.known_on else None,
        known_on_precision=Precision(row.known_on_precision),
    )


def _entity_data(row: WorldEntity) -> EntityData:
    return EntityData(
        id=row.id,
        label=row.label,
        type_key=row.type_key,
        type_source=row.type_source,
        described=row.described,
        described_in=row.described_in,
        created_at=ensure_utc(row.created_at),
    )


def _class_def(row: WorldClass) -> ClassDef:
    return ClassDef(
        key=row.key,
        label=row.label,
        parent_keys=tuple(str(item) for item in row.parent_keys),
        disjoint_with=tuple(str(item) for item in row.disjoint_with),
        iri=row.iri,
        id=row.id,
    )


def _relation_def(row: WorldRelation) -> RelationDef:
    return RelationDef(
        key=row.key,
        label=row.label,
        kind=RelationKind(row.kind),
        domain_class=row.domain_class,
        range_class=row.range_class,
        functional=row.functional,
        inverse_functional=row.inverse_functional,
        transitive=row.transitive,
        symmetric=row.symmetric,
        asymmetric=row.asymmetric,
        irreflexive=row.irreflexive,
        value_type=ValueType(row.value_type),
        value_unit=row.value_unit,
        value_choices=tuple(row.value_choices),
        inverse_of=row.inverse_of,
        sub_property_of=row.sub_property_of,
        iri=row.iri,
        id=row.id,
    )


def _proposal_data(row: WorldProposal) -> ProposalData:
    return ProposalData(
        id=row.id,
        kind=row.kind,
        payload=dict(row.payload),
        status=ProposalStatus(row.status),
        proposer_kind=SourceKind(row.proposer_kind),
        proposer=row.proposer,
        rationale=row.rationale,
        gate=dict(row.gate),
        decided_by=row.decided_by,
        decided_at=ensure_utc(row.decided_at) if row.decided_at else None,
        decision_reason=row.decision_reason,
        fact_id=row.fact_id,
        created_at=ensure_utc(row.created_at),
        reversed_at=ensure_utc(row.reversed_at) if row.reversed_at else None,
    )


def _merge_data(row: WorldEntityMerge) -> MergeData:
    return MergeData(
        id=row.id,
        survivor_id=row.survivor_id,
        merged_id=row.merged_id,
        actor=row.actor,
        reason=row.reason,
        created_at=ensure_utc(row.created_at),
        reverted_at=ensure_utc(row.reverted_at) if row.reverted_at else None,
        reverted_by=row.reverted_by,
        revert_reason=row.revert_reason,
    )


def _evidence_data(row: WorldEvidence) -> EvidenceData:
    return EvidenceData(
        id=row.id,
        fact_id=row.fact_id,
        source_ref=row.source_ref,
        chunk_index=row.chunk_index,
        quote=row.quote,
        start_offset=row.start_offset,
        end_offset=row.end_offset,
        doc_time=ensure_utc(row.doc_time) if row.doc_time else None,
        document_id=row.document_id,
    )


def _decision_data(row: WorldDecision) -> DecisionData:
    return DecisionData(
        id=row.id,
        title=row.title,
        outcome=row.outcome,
        actor=row.actor,
        as_of=ensure_utc(row.as_of),
        at=ensure_utc(row.at),
        fact_ids=tuple(uuid.UUID(str(f)) for f in row.fact_ids),
        links=dict(row.links),
        created_at=ensure_utc(row.created_at),
        key=row.key,
    )


class WorldRepository:
    """Workspace-scoped SQL over the world tables (flush-only)."""

    def __init__(self, session: Session, *, removal_key: RemovalKey | None = None) -> None:
        self._session = session
        self._removal_key = removal_key

    @property
    def session(self) -> Session:
        return self._session

    def removals(self, workspace_id: uuid.UUID) -> Removals:
        """What this workspace removed for good (#759)."""
        return Removals.of(self._session, workspace_id, self._removal_key)

    def removal_reasons(
        self, workspace_id: uuid.UUID, fact_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        """The kind of reason each removed fact among ``fact_ids`` was removed for."""
        if not fact_ids:
            return {}
        rows = self._session.execute(
            select(WorldRemoval.target_id, WorldRemoval.reason_kind).where(
                WorldRemoval.workspace_id == workspace_id, WorldRemoval.target_id.in_(fact_ids)
            )
        )
        return {row.target_id: row.reason_kind for row in rows}

    @property
    def removal_key(self) -> RemovalKey | None:
        return self._removal_key

    # --- ontology ------------------------------------------------------ #

    def insert_class(
        self,
        workspace_id: uuid.UUID,
        definition: ClassDef,
        *,
        import_id: uuid.UUID | None = None,
        now: datetime,
    ) -> ClassDef:
        row = WorldClass(
            workspace_id=workspace_id,
            key=definition.key,
            label=definition.label,
            parent_keys=list(definition.parent_keys),
            disjoint_with=list(definition.disjoint_with),
            iri=definition.iri,
            import_id=import_id,
            created_at=now,
            updated_at=now,
        )
        self._session.add(row)
        self._session.flush()
        note_change(self._session, workspace_id)
        return _class_def(row)

    def get_class(self, workspace_id: uuid.UUID, key: str) -> ClassDef | None:
        row = self._session.scalars(
            select(WorldClass).where(WorldClass.workspace_id == workspace_id, WorldClass.key == key)
        ).first()
        return _class_def(row) if row is not None else None

    def list_classes(self, workspace_id: uuid.UUID) -> list[ClassDef]:
        rows = self._session.scalars(
            select(WorldClass)
            .where(WorldClass.workspace_id == workspace_id)
            .order_by(WorldClass.key)
        ).all()
        return [_class_def(row) for row in rows]

    def insert_relation(
        self,
        workspace_id: uuid.UUID,
        definition: RelationDef,
        *,
        import_id: uuid.UUID | None = None,
        now: datetime,
    ) -> RelationDef:
        row = WorldRelation(
            workspace_id=workspace_id,
            key=definition.key,
            label=definition.label,
            kind=definition.kind.value,
            domain_class=definition.domain_class,
            range_class=definition.range_class,
            functional=definition.functional,
            inverse_functional=definition.inverse_functional,
            transitive=definition.transitive,
            symmetric=definition.symmetric,
            asymmetric=definition.asymmetric,
            irreflexive=definition.irreflexive,
            value_type=definition.value_type.value,
            value_unit=definition.value_unit,
            value_choices=list(definition.value_choices),
            inverse_of=definition.inverse_of,
            sub_property_of=definition.sub_property_of,
            iri=definition.iri,
            import_id=import_id,
            created_at=now,
            updated_at=now,
        )
        self._session.add(row)
        self._session.flush()
        note_change(self._session, workspace_id)
        return _relation_def(row)

    def get_relation(self, workspace_id: uuid.UUID, key: str) -> RelationDef | None:
        row = self._session.scalars(
            select(WorldRelation).where(
                WorldRelation.workspace_id == workspace_id, WorldRelation.key == key
            )
        ).first()
        return _relation_def(row) if row is not None else None

    def list_relations(self, workspace_id: uuid.UUID) -> list[RelationDef]:
        rows = self._session.scalars(
            select(WorldRelation)
            .where(WorldRelation.workspace_id == workspace_id)
            .order_by(WorldRelation.key)
        ).all()
        return [_relation_def(row) for row in rows]

    def update_class(
        self, workspace_id: uuid.UUID, definition: ClassDef, *, now: datetime
    ) -> ClassDef:
        """Store ``definition`` over the class with its key."""
        row = self._session.scalars(
            select(WorldClass).where(
                WorldClass.workspace_id == workspace_id, WorldClass.key == definition.key
            )
        ).one()
        row.label = definition.label
        row.parent_keys = list(definition.parent_keys)
        row.disjoint_with = list(definition.disjoint_with)
        row.iri = definition.iri
        row.updated_at = now
        self._session.flush()
        note_change(self._session, workspace_id)
        return _class_def(row)

    def update_relation(
        self, workspace_id: uuid.UUID, definition: RelationDef, *, now: datetime
    ) -> RelationDef:
        """Store ``definition`` over the relation with its key."""
        row = self._session.scalars(
            select(WorldRelation).where(
                WorldRelation.workspace_id == workspace_id, WorldRelation.key == definition.key
            )
        ).one()
        row.label = definition.label
        row.kind = definition.kind.value
        row.domain_class = definition.domain_class
        row.range_class = definition.range_class
        row.functional = definition.functional
        row.inverse_functional = definition.inverse_functional
        row.transitive = definition.transitive
        row.symmetric = definition.symmetric
        row.asymmetric = definition.asymmetric
        row.irreflexive = definition.irreflexive
        row.value_type = definition.value_type.value
        row.value_unit = definition.value_unit
        row.value_choices = list(definition.value_choices)
        row.inverse_of = definition.inverse_of
        row.sub_property_of = definition.sub_property_of
        row.iri = definition.iri
        row.updated_at = now
        self._session.flush()
        note_change(self._session, workspace_id)
        return _relation_def(row)

    def delete_class(self, workspace_id: uuid.UUID, key: str) -> None:
        self._session.execute(
            delete(WorldClass).where(WorldClass.workspace_id == workspace_id, WorldClass.key == key)
        )

    def delete_relation(self, workspace_id: uuid.UUID, key: str) -> None:
        self._session.execute(
            delete(WorldRelation).where(
                WorldRelation.workspace_id == workspace_id, WorldRelation.key == key
            )
        )

    def count_entities_of_type(self, workspace_id: uuid.UUID, type_key: str) -> int:
        return (
            self._session.scalar(
                select(func.count()).where(
                    WorldEntity.workspace_id == workspace_id, WorldEntity.type_key == type_key
                )
            )
            or 0
        )

    def retype_entities(
        self, workspace_id: uuid.UUID, old_key: str, new_key: str, *, now: datetime
    ) -> None:
        """Move every thing of one type to another; who set the type stays as it was."""
        self._session.execute(
            update(WorldEntity)
            .where(WorldEntity.workspace_id == workspace_id, WorldEntity.type_key == old_key)
            .values(type_key=new_key, updated_at=now)
        )

    def count_live_facts_of_type(self, workspace_id: uuid.UUID, type_key: str) -> int:
        """How many live facts are about, or point at, a thing of that type."""
        things = select(WorldEntity.id).where(
            WorldEntity.workspace_id == workspace_id, WorldEntity.type_key == type_key
        )
        return (
            self._session.scalar(
                select(func.count()).where(
                    WorldFact.workspace_id == workspace_id,
                    WorldFact.invalidated_at.is_(None),
                    or_(WorldFact.subject_id.in_(things), WorldFact.object_id.in_(things)),
                )
            )
            or 0
        )

    def keys_in_use(self, workspace_id: uuid.UUID) -> tuple[set[str], set[str]]:
        """The class keys some thing has, and the relation keys some live fact has."""
        types = self._session.scalars(
            select(WorldEntity.type_key).where(WorldEntity.workspace_id == workspace_id).distinct()
        )
        predicates = self._session.scalars(
            select(WorldFact.predicate_key)
            .where(WorldFact.workspace_id == workspace_id, WorldFact.invalidated_at.is_(None))
            .distinct()
        )
        return {key for key in types if key}, {key for key in predicates if key}

    # --- entities ------------------------------------------------------ #

    def lock_names(self, workspace_id: uuid.UUID) -> None:
        """Until this transaction ends, nobody else looks up or adds a name here.

        So two writers naming the same new thing go one after the other, and the second
        finds the first's. SQLite has no such lock and serialises its writers itself.
        """
        if self._session.get_bind().dialect.name == "postgresql":
            key = func.hashtextextended(f"world_names:{workspace_id}", 0)
            self._session.execute(select(func.pg_advisory_xact_lock(key)))

    def insert_entity(
        self,
        workspace_id: uuid.UUID,
        *,
        label: str,
        type_key: str | None = None,
        type_source: str | None = None,
        described: bool = False,
        described_in: str | None = None,
        now: datetime,
    ) -> EntityData:
        row = WorldEntity(
            workspace_id=workspace_id,
            label=_masked(label),
            type_key=type_key,
            type_source=type_source,
            described=described,
            described_in=described_in,
            created_at=now,
            updated_at=now,
        )
        self._session.add(row)
        self._session.flush()
        return _entity_data(row)

    def _entity_row(self, workspace_id: uuid.UUID, entity_id: uuid.UUID) -> WorldEntity | None:
        row = self._session.get(WorldEntity, entity_id)
        if row is None or row.workspace_id != workspace_id:
            return None
        return row

    def get_entity(self, workspace_id: uuid.UUID, entity_id: uuid.UUID) -> EntityData | None:
        row = self._entity_row(workspace_id, entity_id)
        return _entity_data(row) if row is not None else None

    def entities_of_kinds(
        self, workspace_id: uuid.UUID, kinds: Sequence[str], *, as_of: datetime
    ) -> list[EntityData]:
        """The things that had one of ``kinds`` as known at ``as_of``."""
        past = WorldEntityPast
        renamed = select(past.entity_id).where(
            past.workspace_id == workspace_id, past.created_at > as_of
        )
        there = (WorldEntity.workspace_id == workspace_id, WorldEntity.created_at <= as_of)
        same = self._session.scalars(
            select(WorldEntity).where(
                *there, WorldEntity.type_key.in_(kinds), WorldEntity.id.not_in(renamed)
            )
        )
        was = self._session.scalars(select(WorldEntity).where(*there, WorldEntity.id.in_(renamed)))
        found = [
            *map(_entity_data, same),
            *(
                entity
                for entity in self._entities_as_of(workspace_id, was.all(), as_of)
                if entity.type_key in kinds
            ),
        ]
        return sorted(found, key=lambda entity: (entity.label.casefold(), str(entity.id)))

    def list_entities(self, workspace_id: uuid.UUID) -> list[EntityData]:
        rows = self._session.scalars(
            select(WorldEntity)
            .where(WorldEntity.workspace_id == workspace_id)
            .order_by(WorldEntity.created_at, WorldEntity.id)
        ).all()
        return [_entity_data(row) for row in rows]

    def search_entities(
        self,
        workspace_id: uuid.UUID,
        *,
        q: str | None,
        type_key: str | None,
        at: datetime,
        as_of: datetime,
        limit: int,
        offset: int,
    ) -> list[EntityData]:
        rows = self._session.scalars(
            select(WorldEntity)
            .where(*self._entity_matches(workspace_id, q=q, type_key=type_key, at=at, as_of=as_of))
            .order_by(WorldEntity.label, WorldEntity.id)
            .limit(limit)
            .offset(offset)
        ).all()
        return self._entities_as_of(workspace_id, rows, as_of)

    def _entities_as_of(
        self, workspace_id: uuid.UUID, rows: Sequence[WorldEntity], as_of: datetime
    ) -> list[EntityData]:
        """Things with the name and kind they had at ``as_of``."""
        changes = self._session.scalars(
            select(WorldEntityPast)
            .where(
                WorldEntityPast.workspace_id == workspace_id,
                WorldEntityPast.entity_id.in_([row.id for row in rows]),
                WorldEntityPast.created_at > as_of,
            )
            .order_by(WorldEntityPast.created_at.desc())
        )
        was = {change.entity_id: change for change in changes}  # the first after as_of
        return [
            replace(
                _entity_data(row),
                label=past.label,
                type_key=past.type_key,
                type_source=past.type_source,
            )
            if (past := was.get(row.id)) is not None
            else _entity_data(row)
            for row in rows
        ]

    @staticmethod
    def _entity_matches(
        workspace_id: uuid.UUID,
        *,
        q: str | None,
        type_key: str | None,
        at: datetime,
        as_of: datetime,
    ) -> list[ColumnElement[bool]]:
        matches = [WorldEntity.workspace_id == workspace_id]
        if type_key is not None:
            was = _entity_as_of(WorldEntity.type_key, WorldEntityPast.type_key, as_of)
            matches.append(was == type_key)
        if q:
            needle = q.casefold()
            named = (
                select(WorldFact.subject_id)
                .where(
                    WorldFact.workspace_id == workspace_id,
                    WorldFact.predicate_key == "known_as",
                    func.lower(func.coalesce(WorldFact.value, "")).contains(needle),
                    _holds_at_sql(at),
                    _held_at_sql(as_of),
                )
                .scalar_subquery()
            )
            matches.append(
                or_(
                    func.lower(
                        _entity_as_of(WorldEntity.label, WorldEntityPast.label, as_of)
                    ).contains(needle),
                    WorldEntity.id.in_(named),
                )
            )
        return matches

    def find_entities(
        self,
        workspace_id: uuid.UUID,
        *,
        q: str | None,
        type_key: str | None,
        without_relation: str | None,
        survivors: Mapping[uuid.UUID, uuid.UUID],
        at: datetime,
        as_of: datetime,
        limit: int,
        offset: int,
    ) -> tuple[list[EntityData], int]:
        """One page of the matching things, and how many there are.

        ``survivors`` maps each merged thing to the one it became, which is found in its
        place. ``without_relation`` keeps those with no value for that relation.
        """
        merged = list(survivors)

        def now_of(ids: Select[Any], column: InstrumentedAttribute[uuid.UUID]) -> set[uuid.UUID]:
            """What the merged things among ``ids`` became."""
            return {survivors[i] for i in self._session.scalars(ids.where(column.in_(merged)))}

        matches = self._entity_matches(workspace_id, q=q, type_key=type_key, at=at, as_of=as_of)
        stmt = select(WorldEntity).where(
            WorldEntity.workspace_id == workspace_id,
            WorldEntity.id.not_in(merged),
            or_(
                and_(*matches),
                WorldEntity.id.in_(now_of(select(WorldEntity.id).where(*matches), WorldEntity.id)),
            ),
        )
        if without_relation is not None:
            having = select(WorldFact.subject_id).where(
                WorldFact.workspace_id == workspace_id,
                WorldFact.predicate_key == without_relation,
                WorldFact.mood.is_(None),
                _holds_at_sql(at),
                _held_at_sql(as_of),
            )
            stmt = stmt.where(
                WorldEntity.id.not_in(having),
                WorldEntity.id.not_in(now_of(having, WorldFact.subject_id)),
            )
        total = self._session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        rows = self._session.scalars(
            stmt.order_by(WorldEntity.label, WorldEntity.id).limit(limit).offset(offset)
        ).all()
        return self._entities_as_of(workspace_id, rows, as_of), total

    def entities_by_ids(
        self,
        workspace_id: uuid.UUID,
        entity_ids: Iterable[uuid.UUID],
        *,
        as_of: datetime | None = None,
    ) -> dict[uuid.UUID, EntityData]:
        rows = self._session.scalars(
            select(WorldEntity).where(
                WorldEntity.workspace_id == workspace_id, WorldEntity.id.in_(list(entity_ids))
            )
        ).all()
        if as_of is None:
            return {row.id: _entity_data(row) for row in rows}
        return {entity.id: entity for entity in self._entities_as_of(workspace_id, rows, as_of)}

    def change_entity(
        self,
        workspace_id: uuid.UUID,
        entity_id: uuid.UUID,
        *,
        label: str,
        type_key: str | None,
        now: datetime,
    ) -> EntityData:
        """Give a thing the name and kind a person chose; what they were is kept."""
        row = self._entity_row(workspace_id, entity_id)
        if row is None:
            raise NotFoundError(f"no entity {entity_id}")
        self._session.add(
            WorldEntityPast(
                workspace_id=workspace_id,
                entity_id=entity_id,
                label=row.label,
                type_key=row.type_key,
                type_source=row.type_source,
                created_at=now,
                updated_at=now,
            )
        )
        row.label = _masked(label)
        if type_key != row.type_key:
            row.type_key = type_key
            row.type_source = "person"
        row.updated_at = now
        self._session.flush()
        return _entity_data(row)

    def set_entity_type(
        self,
        workspace_id: uuid.UUID,
        entity_id: uuid.UUID,
        *,
        type_key: str | None,
        source: str | None,
        now: datetime,
    ) -> EntityData:
        """Set an entity's type; a person-set type is final for models.

        When a model-sourced assignment would overwrite a person-set type it
        is refused as a no-op (the existing type stands).
        """
        row = self._entity_row(workspace_id, entity_id)
        if row is None:
            raise NotFoundError(f"no entity {entity_id}")
        if row.type_source == "person" and source != "person" and row.type_key is not None:
            return _entity_data(row)
        row.type_key = type_key
        row.type_source = source
        row.updated_at = now
        self._session.flush()
        return _entity_data(row)

    # --- facts --------------------------------------------------------- #

    def insert_fact(
        self,
        workspace_id: uuid.UUID,
        statement: Statement,
        *,
        source_kind: SourceKind,
        actor: str,
        proposal_id: uuid.UUID | None = None,
        supersedes_id: uuid.UUID | None = None,
        now: datetime,
        copied: bool = False,
    ) -> tuple[FactData, bool]:
        """Append a fact, or return the existing live duplicate.

        A statement that was removed for good raises :class:`RemovedError`, unless it is
        ``copied`` from a fact that stayed.

        Dedup is the partial unique index, not a read-then-write check: the
        insert runs in a SAVEPOINT and an integrity conflict resolves to the
        live row the index protected. Returns ``(fact, created)``.
        """
        statement = replace(
            statement,
            phrase=_masked(statement.phrase),
            value=_masked(statement.value),
            qualifiers=_masked(statement.qualifiers),
        )
        if not copied:
            self._refuse_removed(workspace_id, statement)
        key = dedup_key(statement)
        row = WorldFact(
            workspace_id=workspace_id,
            subject_id=statement.subject_id,
            phrase=statement.phrase,
            predicate_key=statement.predicate_key,
            object_id=statement.object_id,
            value=statement.value,
            value_norm=None if statement.value_norm is None else dict(statement.value_norm),
            layer=statement.layer.value,
            mood=statement.mood.value if statement.mood is not None else None,
            qualifiers=dict(statement.qualifiers),
            confidence=statement.confidence,
            valid_from=statement.valid_from.instant,
            valid_from_precision=statement.valid_from.precision.value,
            valid_to=statement.valid_to.instant,
            valid_to_precision=statement.valid_to.precision.value,
            known_on=statement.known_on.instant,
            known_on_precision=statement.known_on.precision.value,
            end_derived=statement.end_derived,
            end_after_period=statement.valid_to.end_after_period,
            source_kind=source_kind.value,
            actor=actor,
            proposal_id=proposal_id,
            supersedes_id=supersedes_id,
            dedup_key=key,
            created_at=now,
            updated_at=now,
        )
        try:
            with self._session.begin_nested():
                self._session.add(row)
                self._session.flush()
        except IntegrityError:
            existing = self._session.scalars(
                select(WorldFact).where(
                    WorldFact.workspace_id == workspace_id,
                    WorldFact.dedup_key == key,
                    WorldFact.invalidated_at.is_(None),
                )
            ).first()
            if existing is None:
                raise
            return _fact_data(existing), False
        note_change(self._session, workspace_id)
        return _fact_data(row), True

    def _refuse_removed(self, workspace_id: uuid.UUID, statement: Statement) -> None:
        removals = self.removals(workspace_id)
        if not removals.any_statements:
            return
        ends = [statement.subject_id, statement.object_id]
        labels = self.entities_by_ids(workspace_id, [end for end in ends if end is not None])
        subjects, objects = ([str(end), labels[end].label] if end in labels else [] for end in ends)
        hashes = removals.statement(
            subjects,
            [statement.phrase, statement.predicate_key or statement.phrase],
            objects if statement.value is None else [statement.value],
        )
        if removals.refuses(hashes):
            raise RemovedError("this fact was removed for good, so it can't be added again")

    def live_twin(self, workspace_id: uuid.UUID, fact: FactData) -> FactData | None:
        """The live fact that says exactly what ``fact`` says."""
        row = self._session.scalar(
            select(WorldFact).where(
                WorldFact.workspace_id == workspace_id,
                WorldFact.dedup_key == fact.dedup_key,
                WorldFact.invalidated_at.is_(None),
            )
        )
        return _fact_data(row) if row is not None else None

    def _fact_row(self, workspace_id: uuid.UUID, fact_id: uuid.UUID) -> WorldFact | None:
        row = self._session.get(WorldFact, fact_id)
        if row is None or row.workspace_id != workspace_id:
            return None
        return row

    def get_fact(self, workspace_id: uuid.UUID, fact_id: uuid.UUID) -> FactData | None:
        row = self._fact_row(workspace_id, fact_id)
        return _fact_data(row) if row is not None else None

    def invalidate_fact(
        self,
        workspace_id: uuid.UUID,
        fact_id: uuid.UUID,
        *,
        reason: InvalidatedReason,
        now: datetime,
    ) -> FactData:
        """The one permitted ``world_fact`` update: the tombstone stamp."""
        row = self._fact_row(workspace_id, fact_id)
        if row is None:
            raise NotFoundError(f"no fact {fact_id}")
        # Conditional on still-live in the database, so a concurrent
        # invalidation is a 409 here, not a trigger error (500) on flush.
        result = cast(
            "CursorResult[Any]",
            self._session.execute(
                update(WorldFact)
                .where(
                    WorldFact.id == fact_id,
                    WorldFact.workspace_id == workspace_id,
                    WorldFact.invalidated_at.is_(None),
                )
                .values(
                    invalidated_at=now,
                    invalidated_reason=reason.value,
                    updated_at=now,
                )
            ),
        )
        if (result.rowcount or 0) != 1:
            raise ConflictError(f"fact {fact_id} is already invalidated")
        self._session.flush()
        note_change(self._session, workspace_id)
        self._session.refresh(row)
        return _fact_data(row)

    def query_facts(
        self,
        workspace_id: uuid.UUID,
        *,
        at: datetime,
        as_of: datetime,
        subject_ids: Sequence[uuid.UUID] | None = None,
        object_ids: Sequence[uuid.UUID] | None = None,
        predicate_key: str | None = None,
        predicate_keys: Collection[str] | None = None,
        phrases: Collection[str] | None = None,
        layer: Layer | None = None,
        doubtful: bool = False,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[FactData]:
        """Facts holding at ``at`` as believed at ``as_of`` (both clocks).

        ``phrases`` are those, as written, of facts that have no relation.
        """
        stmt = select(WorldFact).where(
            WorldFact.workspace_id == workspace_id,
            _holds_at_sql(at),
            _held_at_sql(as_of),
            _shown_sql(as_of),
        )
        if doubtful:
            stmt = stmt.where(_doubtful_sql())
        if subject_ids is not None:
            stmt = stmt.where(WorldFact.subject_id.in_(list(subject_ids)))
        if object_ids is not None:
            stmt = stmt.where(WorldFact.object_id.in_(list(object_ids)))
        if predicate_key is not None:
            stmt = stmt.where(WorldFact.predicate_key == predicate_key)
        if predicate_keys is not None:
            stmt = stmt.where(WorldFact.predicate_key.in_(predicate_keys))
        if phrases is not None:
            stmt = stmt.where(WorldFact.predicate_key.is_(None), WorldFact.phrase.in_(phrases))
        if layer is not None:
            stmt = stmt.where(WorldFact.layer == layer.value)
        stmt = stmt.order_by(WorldFact.created_at, WorldFact.id)
        if limit is not None:
            stmt = stmt.limit(limit)
        if offset:
            stmt = stmt.offset(offset)
        return [_fact_data(row) for row in self._session.scalars(stmt).all()]

    def count_doubtful(self, workspace_id: uuid.UUID, *, now: datetime) -> int:
        """How many facts :meth:`query_facts` gives now with ``doubtful``."""
        return (
            self._session.scalar(
                select(func.count()).where(
                    WorldFact.workspace_id == workspace_id,
                    _holds_at_sql(now),
                    _held_at_sql(now),
                    _shown_sql(now),
                    _doubtful_sql(),
                )
            )
            or 0
        )

    def facts_known_later(
        self,
        workspace_id: uuid.UUID,
        entity_ids: Sequence[uuid.UUID],
        *,
        at: datetime,
        as_of: datetime,
    ) -> list[FactData]:
        """Facts about the things that SCF knows to hold only from some day after ``at``."""
        rows = self._session.scalars(
            select(WorldFact)
            .where(
                WorldFact.workspace_id == workspace_id,
                _about(entity_ids),
                _known_after_sql(at),
                _held_at_sql(as_of),
                _shown_sql(as_of),
            )
            .order_by(WorldFact.created_at, WorldFact.id)
        )
        return [_fact_data(row) for row in rows]

    def links(
        self,
        workspace_id: uuid.UUID,
        entity_ids: Sequence[uuid.UUID],
        *,
        at: datetime,
        as_of: datetime,
        limit: int | None = None,
    ) -> list[Link]:
        """The facts between two things that touch one of ``entity_ids``; plans are left out."""
        rows = self._session.execute(
            select(
                WorldFact.id,
                WorldFact.subject_id,
                WorldFact.phrase,
                WorldFact.predicate_key,
                WorldFact.object_id,
            )
            .where(
                WorldFact.workspace_id == workspace_id,
                WorldFact.mood.is_(None),
                _holds_at_sql(at),
                _held_at_sql(as_of),
                _shown_sql(as_of),
                WorldFact.object_id.is_not(None),
                _about(entity_ids),
            )
            .order_by(WorldFact.created_at, WorldFact.id)
            .limit(limit)
        ).all()
        return [Link._make(row) for row in rows]

    def count_facts(
        self,
        workspace_id: uuid.UUID,
        entity_ids: Sequence[uuid.UUID],
        *,
        at: datetime,
        as_of: datetime,
    ) -> dict[tuple[uuid.UUID, uuid.UUID | None], int]:
        """How many facts there are by subject and object, for those touching ``entity_ids``.

        A thing's names are not counted.
        """
        rows = self._session.execute(
            select(WorldFact.subject_id, WorldFact.object_id, func.count())
            .where(
                WorldFact.workspace_id == workspace_id,
                _holds_at_sql(at),
                _held_at_sql(as_of),
                _shown_sql(as_of),
                func.coalesce(WorldFact.predicate_key, "") != "known_as",
                _about(entity_ids),
            )
            .group_by(WorldFact.subject_id, WorldFact.object_id)
        ).all()
        return {(subject, obj): count for subject, obj, count in rows}

    def fact_page(
        self, workspace_id: uuid.UUID, *, as_of: datetime, after: uuid.UUID | None, limit: int
    ) -> list[FactData]:
        """The next facts by id, withdrawn ones too, as they were known at ``as_of``; not those
        removed for good."""
        stmt = select(WorldFact).where(
            WorldFact.workspace_id == workspace_id,
            WorldFact.created_at <= ensure_utc(as_of),
            WorldFact.removed_at.is_(None),
        )
        if after is not None:
            stmt = stmt.where(WorldFact.id > after)
        rows = self._session.scalars(stmt.order_by(WorldFact.id).limit(limit))
        return [known_by(_fact_data(row), as_of) for row in rows]

    def entity_page(
        self, workspace_id: uuid.UUID, *, as_of: datetime, after: uuid.UUID | None, limit: int
    ) -> list[EntityData]:
        """The next things by id, with the names and kinds they had at ``as_of``."""
        stmt = select(WorldEntity).where(
            WorldEntity.workspace_id == workspace_id, WorldEntity.created_at <= ensure_utc(as_of)
        )
        if after is not None:
            stmt = stmt.where(WorldEntity.id > after)
        rows = self._session.scalars(stmt.order_by(WorldEntity.id).limit(limit)).all()
        return self._entities_as_of(workspace_id, rows, ensure_utc(as_of))

    def facts_by_ids(
        self, workspace_id: uuid.UUID, fact_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, FactData]:
        if not fact_ids:
            return {}
        rows = self._session.scalars(
            select(WorldFact).where(
                WorldFact.workspace_id == workspace_id,
                WorldFact.id.in_(list(fact_ids)),
            )
        ).all()
        return {row.id: _fact_data(row) for row in rows}

    def live_ids(self, workspace_id: uuid.UUID) -> set[uuid.UUID]:
        """The facts nobody withdrew, as the database has them now."""
        return set(
            self._session.scalars(
                select(WorldFact.id).where(
                    WorldFact.workspace_id == workspace_id, WorldFact.invalidated_at.is_(None)
                )
            )
        )

    def count_stated(self, workspace_id: uuid.UUID, *, as_of: datetime) -> int:
        """How many facts were held at ``as_of``, but for what was worked out."""
        stmt = select(func.count()).where(
            WorldFact.workspace_id == workspace_id,
            WorldFact.layer != Layer.DERIVED.value,
            _held_at_sql(as_of),
        )
        return self._session.scalar(stmt) or 0

    def group_facts(
        self,
        workspace_id: uuid.UUID,
        *,
        as_of: datetime,
        predicate_key: str | None = None,
        predicate_keys: Collection[str] | None = None,
        layer: Layer | None = None,
        subject_ids: Sequence[uuid.UUID] | None = None,
        object_ids: Sequence[uuid.UUID] | None = None,
    ) -> list[FactData]:
        """Facts held at ``as_of`` across all world times.

        The working set for temporal closing and reasoning, where filtering
        by ``holds_at(now)`` would hide future-dated successors and premises.
        Uses the one ``held_at`` SQL rendering; invalidated rows a caller
        still sees are only those invalidated after ``as_of``.
        """
        stmt = select(WorldFact).where(
            WorldFact.workspace_id == workspace_id,
            _held_at_sql(as_of),
        )
        if subject_ids is not None:
            stmt = stmt.where(WorldFact.subject_id.in_(list(subject_ids)))
        if object_ids is not None:
            stmt = stmt.where(WorldFact.object_id.in_(list(object_ids)))
        if predicate_key is not None:
            stmt = stmt.where(WorldFact.predicate_key == predicate_key)
        if predicate_keys is not None:
            stmt = stmt.where(WorldFact.predicate_key.in_(predicate_keys))
        if layer is not None:
            stmt = stmt.where(WorldFact.layer == layer.value)
        stmt = stmt.order_by(WorldFact.created_at, WorldFact.id)
        return [_fact_data(row) for row in self._session.scalars(stmt).all()]

    def facts_about(
        self,
        workspace_id: uuid.UUID,
        entity_ids: Sequence[uuid.UUID],
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[FactData]:
        """Every fact (any status) with one of ``entity_ids`` at either end, in date order.

        A fact without a start goes by the day it was known true on, or else by its end; one
        with no date at all comes last.
        """
        date = func.coalesce(WorldFact.valid_from, WorldFact.known_on, WorldFact.valid_to)
        rows = self._session.scalars(
            select(WorldFact)
            .where(WorldFact.workspace_id == workspace_id, _about(entity_ids), _shown_sql())
            .order_by(date.is_(None), date, WorldFact.created_at, WorldFact.id)
            .limit(limit)
            .offset(offset)
        ).all()
        return [_fact_data(row) for row in rows]

    def fact_changes(
        self,
        workspace_id: uuid.UUID,
        entity_ids: Sequence[uuid.UUID] | None,
        *,
        since: datetime | None,
        until: datetime | None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[tuple[Literal["asserted", "invalidated"], uuid.UUID, datetime]]:
        """What was recorded or invalidated, which fact and when, newest first.

        ``entity_ids`` keeps the facts with one of them at either end.
        """

        def events(kind: str, moment: InstrumentedAttribute[Any]) -> Select[str, uuid.UUID, Any]:
            stmt = select(
                literal(kind).label("kind"), WorldFact.id.label("id"), moment.label("moment")
            ).where(WorldFact.workspace_id == workspace_id, moment.is_not(None), _shown_sql())
            if entity_ids is not None:
                stmt = stmt.where(_about(entity_ids))
            if since is not None:
                stmt = stmt.where(moment >= since)
            if until is not None:
                stmt = stmt.where(moment < until)
            return stmt

        both = union_all(
            events("asserted", WorldFact.created_at),
            events("invalidated", WorldFact.invalidated_at),
        ).subquery()
        rows = self._session.execute(
            select(both.c.kind, both.c.id, both.c.moment)
            .order_by(both.c.moment.desc(), both.c.kind, both.c.id)
            .limit(limit)
            .offset(offset)
        ).all()
        return [(kind, fact_id, ensure_utc(moment)) for kind, fact_id, moment in rows]

    # --- words linked to the vocabulary (#762) -------------------------- #

    def phrases_used(self, workspace_id: uuid.UUID) -> list[str]:
        """Each phrase, as written, that a fact has or had instead of a relation."""
        used = select(WorldFact.phrase).where(
            WorldFact.workspace_id == workspace_id, WorldFact.predicate_key.is_(None)
        )
        return list(self._session.scalars(used.distinct()))

    def open_phrases(self, workspace_id: uuid.UUID) -> dict[str, int]:
        """Each phrase, as written, that a live fact has instead of a relation; how many do."""
        rows = self._session.execute(
            select(WorldFact.phrase, func.count().label("uses"))
            .where(*self._open(workspace_id))
            .group_by(WorldFact.phrase)
        )
        return {row.phrase: row.uses for row in rows}

    def open_facts(
        self, workspace_id: uuid.UUID, phrases: Iterable[str], *, limit: int | None = None
    ) -> list[FactData]:
        """The live facts that say one of ``phrases``, as written, instead of a relation."""
        rows = self._session.scalars(
            select(WorldFact)
            .where(*self._open(workspace_id), WorldFact.phrase.in_(list(phrases)))
            .order_by(WorldFact.created_at, WorldFact.id)
            .limit(limit)
        )
        return [_fact_data(row) for row in rows]

    @staticmethod
    def _open(workspace_id: uuid.UUID) -> tuple[ColumnElement[bool], ...]:
        return (
            WorldFact.workspace_id == workspace_id,
            WorldFact.invalidated_at.is_(None),
            WorldFact.layer == Layer.OPEN.value,
        )

    def phrase_links(self, workspace_id: uuid.UUID) -> list[WorldPhraseLink]:
        return list(
            self._session.scalars(
                select(WorldPhraseLink)
                .where(WorldPhraseLink.workspace_id == workspace_id)
                .order_by(WorldPhraseLink.kind, WorldPhraseLink.phrase_norm)
            )
        )

    def confirm_fact(self, workspace_id: uuid.UUID, fact_id: uuid.UUID, *, decided_by: str) -> None:
        """A person's word on a fact takes the place of the model's check of it."""
        self.lock_names(workspace_id)  # as the check does, so neither writes over the other
        self._keep_word(workspace_id, fact_id, decided_by=decided_by)

    def _word_on(self, workspace_id: uuid.UUID, fact_id: uuid.UUID) -> WorldCheck | None:
        return self._session.scalar(
            select(WorldCheck).where(
                WorldCheck.workspace_id == workspace_id,
                WorldCheck.kind == "fact",
                WorldCheck.key == str(fact_id),
            )
        )

    def _keep_word(self, workspace_id: uuid.UUID, fact_id: uuid.UUID, *, decided_by: str) -> None:
        row = self._word_on(workspace_id, fact_id)
        if row is None:
            row = WorldCheck(workspace_id=workspace_id, kind="fact", key=str(fact_id))
            self._session.add(row)
        if row.decided_by is None:  # who said it first stays, also when two facts become one
            row.verdict, row.decided_by = "confirmed", decided_by
        self._session.flush()

    def dismissed_conflicts(self, workspace_id: uuid.UUID) -> set[str]:
        return set(
            self._session.scalars(
                select(WorldCheck.key).where(
                    WorldCheck.workspace_id == workspace_id, WorldCheck.kind == "conflict"
                )
            )
        )

    def dismiss_conflict(self, workspace_id: uuid.UUID, key: str, *, decided_by: str) -> None:
        self._session.add(
            WorldCheck(
                workspace_id=workspace_id,
                kind="conflict",
                key=key,
                verdict="dismissed",
                decided_by=decided_by,
            )
        )
        self._session.flush()

    def insert_fact_link(
        self,
        workspace_id: uuid.UUID,
        *,
        open_fact_id: uuid.UUID,
        typed_fact_id: uuid.UUID,
        phrase_link_id: uuid.UUID,
        now: datetime,
    ) -> None:
        """Record that a fact in a document's words gave one in the vocabulary's, once."""
        pair = select(WorldFactLink.id).where(
            WorldFactLink.open_fact_id == open_fact_id,
            WorldFactLink.typed_fact_id == typed_fact_id,
        )
        if self._session.scalar(pair) is not None:
            return
        self._session.add(
            WorldFactLink(
                workspace_id=workspace_id,
                open_fact_id=open_fact_id,
                typed_fact_id=typed_fact_id,
                phrase_link_id=phrase_link_id,
                created_at=now,
                updated_at=now,
            )
        )
        self._session.flush()

    def fact_links_of(
        self, workspace_id: uuid.UUID, typed_fact_ids: Sequence[uuid.UUID] | None = None
    ) -> list[WorldFactLink]:
        """Where these facts in the vocabulary's words came from; without ids, the live ones."""
        stmt = select(WorldFactLink).where(WorldFactLink.workspace_id == workspace_id)
        if typed_fact_ids is None:
            stmt = stmt.join(WorldFact, WorldFact.id == WorldFactLink.typed_fact_id).where(
                WorldFact.invalidated_at.is_(None)
            )
        else:
            stmt = stmt.where(WorldFactLink.typed_fact_id.in_(list(typed_fact_ids)))
        return list(
            self._session.scalars(stmt.order_by(WorldFactLink.created_at, WorldFactLink.id))
        )

    def carry_fact_links(
        self, workspace_id: uuid.UUID, old_id: uuid.UUID, new_id: uuid.UUID, *, now: datetime
    ) -> None:
        """Have a fact's corrected copy come from the same words, and keep a person's word on it."""
        word = self._word_on(workspace_id, old_id)
        if word is not None and word.decided_by is not None:
            self._keep_word(workspace_id, new_id, decided_by=word.decided_by)
        for link in self.fact_links_of(workspace_id, [old_id]):
            self.insert_fact_link(
                workspace_id,
                open_fact_id=link.open_fact_id,
                typed_fact_id=new_id,
                phrase_link_id=link.phrase_link_id,
                now=now,
            )

    def successors(
        self, workspace_id: uuid.UUID, fact_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, uuid.UUID]:
        """Map superseded fact id -> the (earliest) fact superseding it."""
        if not fact_ids:
            return {}
        rows = self._session.execute(
            select(WorldFact.supersedes_id, WorldFact.id)
            .where(
                WorldFact.workspace_id == workspace_id,
                WorldFact.supersedes_id.in_(list(fact_ids)),
            )
            .order_by(WorldFact.created_at, WorldFact.id)
        ).all()
        result: dict[uuid.UUID, uuid.UUID] = {}
        for supersedes_id, fact_id in rows:
            if supersedes_id is not None and supersedes_id not in result:
                result[supersedes_id] = fact_id
        return result

    # --- evidence, drops, derivations (append-only) -------------------- #

    def insert_evidence(
        self,
        workspace_id: uuid.UUID,
        *,
        fact_id: uuid.UUID,
        source_ref: str,
        chunk_index: int,
        quote: str,
        start_offset: int,
        end_offset: int,
        doc_time: datetime | None,
        document_id: uuid.UUID | None = None,
        now: datetime,
    ) -> EvidenceData:
        """Record a quote, or return the one this document's reading already recorded."""
        row = WorldEvidence(
            workspace_id=workspace_id,
            fact_id=fact_id,
            source_ref=source_ref,
            chunk_index=chunk_index,
            quote=_masked(quote),
            start_offset=start_offset,
            end_offset=end_offset,
            doc_time=doc_time,
            document_id=document_id,
            created_at=now,
            updated_at=now,
        )
        try:
            with self._session.begin_nested():
                self._session.add(row)
        except IntegrityError:
            existing = self._session.scalar(
                select(WorldEvidence).where(
                    WorldEvidence.fact_id == fact_id,
                    WorldEvidence.document_id == document_id,
                    WorldEvidence.chunk_index == chunk_index,
                    WorldEvidence.start_offset == start_offset,
                )
            )
            if existing is None:
                raise
            row = existing
        return _evidence_data(row)

    def evidence_for(
        self,
        workspace_id: uuid.UUID,
        fact_ids: Sequence[uuid.UUID],
        *,
        as_of: datetime | None = None,
    ) -> dict[uuid.UUID, list[EvidenceData]]:
        """Each fact's quotes; with ``as_of``, those that were recorded by then."""
        if not fact_ids:
            return {}
        stmt = select(WorldEvidence).where(
            WorldEvidence.workspace_id == workspace_id,
            WorldEvidence.fact_id.in_(list(fact_ids)),
        )
        if as_of is not None:
            stmt = stmt.where(WorldEvidence.created_at <= ensure_utc(as_of))
        rows = self._session.scalars(
            stmt.order_by(WorldEvidence.created_at, WorldEvidence.id)
        ).all()
        result: dict[uuid.UUID, list[EvidenceData]] = {}
        for row in rows:
            result.setdefault(row.fact_id, []).append(_evidence_data(row))
        return result

    def facts_read_from(self, workspace_id: uuid.UUID, source_ref: str) -> list[FactData]:
        """The live facts that only documents state, this one among them.

        A fact that a person entered or accepted has evidence without a document.
        """
        rows = self._session.scalars(
            select(WorldFact)
            .where(
                WorldFact.workspace_id == workspace_id,
                WorldFact.invalidated_at.is_(None),
                WorldFact.source_kind == SourceKind.DOCUMENT.value,
                WorldFact.proposal_id.is_(None),
                WorldFact.id.in_(
                    select(WorldEvidence.fact_id).where(
                        WorldEvidence.workspace_id == workspace_id,
                        WorldEvidence.source_ref == source_ref,
                    )
                ),
                WorldFact.id.not_in(
                    select(WorldEvidence.fact_id).where(
                        WorldEvidence.workspace_id == workspace_id,
                        WorldEvidence.document_id.is_(None),
                    )
                ),
                WorldFact.id.not_in(
                    select(WorldProposal.fact_id).where(
                        WorldProposal.workspace_id == workspace_id,
                        WorldProposal.fact_id.is_not(None),
                    )
                ),
            )
            .order_by(WorldFact.created_at, WorldFact.id)
        )
        return [_fact_data(row) for row in rows]

    def facts_of_document(self, workspace_id: uuid.UUID, source_ref: str) -> list[FactData]:
        """The live facts that some version of a document states, but for names."""
        rows = self._session.scalars(
            select(WorldFact)
            .where(
                WorldFact.workspace_id == workspace_id,
                WorldFact.invalidated_at.is_(None),
                WorldFact.predicate_key.is_distinct_from(KNOWN_AS_KEY),
                WorldFact.id.in_(
                    select(WorldEvidence.fact_id).where(
                        WorldEvidence.workspace_id == workspace_id,
                        WorldEvidence.source_ref == source_ref,
                        WorldEvidence.document_id.is_not(None),
                    )
                ),
            )
            .order_by(WorldFact.created_at, WorldFact.id)
        )
        return [_fact_data(row) for row in rows]

    def facts_withdrawn_with(
        self, workspace_id: uuid.UUID, source_ref: str, *, since: datetime
    ) -> list[FactData]:
        """The facts withdrawn since a document was deleted, because it was."""
        rows = self._session.scalars(
            select(WorldFact)
            .where(
                WorldFact.workspace_id == workspace_id,
                WorldFact.invalidated_reason == InvalidatedReason.SOURCE_DELETED.value,
                WorldFact.invalidated_at >= since,
                WorldFact.removed_at.is_(None),
                WorldFact.id.in_(
                    select(WorldEvidence.fact_id).where(
                        WorldEvidence.workspace_id == workspace_id,
                        WorldEvidence.source_ref == source_ref,
                    )
                ),
            )
            .order_by(WorldFact.created_at, WorldFact.id)
        )
        return [_fact_data(row) for row in rows]

    def insert_drop(
        self,
        workspace_id: uuid.UUID,
        *,
        source_ref: str,
        chunk_index: int,
        reason: str,
        item: Mapping[str, Any] | None,
        now: datetime,
    ) -> None:
        self._session.add(
            WorldExtractionDrop(
                workspace_id=workspace_id,
                source_ref=source_ref,
                chunk_index=chunk_index,
                reason=reason,
                item=_masked(item),
                created_at=now,
                updated_at=now,
            )
        )
        self._session.flush()

    def list_drops(
        self, workspace_id: uuid.UUID, *, limit: int | None = None, offset: int = 0
    ) -> list[DropData]:
        """What was read and thrown out, newest first."""
        rows = self._session.scalars(
            select(WorldExtractionDrop)
            .where(WorldExtractionDrop.workspace_id == workspace_id)
            .order_by(WorldExtractionDrop.created_at.desc(), WorldExtractionDrop.id)
            .limit(limit)
            .offset(offset)
        ).all()
        return [
            DropData(
                id=row.id,
                source_ref=row.source_ref,
                chunk_index=row.chunk_index,
                reason=row.reason,
                item=row.item,
                created_at=ensure_utc(row.created_at),
            )
            for row in rows
        ]

    def insert_derivation(
        self,
        workspace_id: uuid.UUID,
        *,
        fact_id: uuid.UUID,
        rule: str,
        premise_ids: Sequence[uuid.UUID],
        now: datetime,
    ) -> None:
        self._session.add(
            WorldDerivation(
                workspace_id=workspace_id,
                fact_id=fact_id,
                rule=rule,
                premise_ids=[str(premise) for premise in premise_ids],
                created_at=now,
                updated_at=now,
            )
        )
        self._session.flush()

    def derivations_for(
        self, workspace_id: uuid.UUID, fact_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, list[DerivationRecord]]:
        if not fact_ids:
            return {}
        rows = self._session.scalars(
            select(WorldDerivation).where(
                WorldDerivation.workspace_id == workspace_id,
                WorldDerivation.fact_id.in_(list(fact_ids)),
            )
        ).all()
        result: dict[uuid.UUID, list[DerivationRecord]] = {}
        for row in rows:
            result.setdefault(row.fact_id, []).append(
                DerivationRecord(
                    fact_id=row.fact_id,
                    rule=row.rule,
                    premise_ids=tuple(uuid.UUID(str(p)) for p in row.premise_ids),
                )
            )
        return result

    # --- proposals ----------------------------------------------------- #

    def insert_proposal(
        self,
        workspace_id: uuid.UUID,
        *,
        kind: str,
        payload: Mapping[str, Any],
        proposer_kind: SourceKind,
        proposer: str,
        rationale: str,
        gate: Mapping[str, Any],
        now: datetime,
        fact_id: uuid.UUID | None = None,
    ) -> ProposalData:
        row = WorldProposal(
            workspace_id=workspace_id,
            kind=kind,
            payload=_masked(payload),
            status=ProposalStatus.PROPOSED.value,
            proposer_kind=proposer_kind.value,
            proposer=proposer,
            rationale=_masked(rationale),
            gate=dict(gate),
            fact_id=fact_id,
            created_at=now,
            updated_at=now,
        )
        self._session.add(row)
        self._session.flush()
        note_change(self._session, workspace_id, ["opinion"])
        return _proposal_data(row)

    def get_proposal(self, workspace_id: uuid.UUID, proposal_id: uuid.UUID) -> ProposalData | None:
        row = self._session.get(WorldProposal, proposal_id)
        if row is None or row.workspace_id != workspace_id:
            return None
        return _proposal_data(row)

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
        stmt = select(WorldProposal).where(WorldProposal.workspace_id == workspace_id)
        if automatic:
            stmt = stmt.where(WorldProposal.decided_by.startswith(POLICY))
        if kinds:
            stmt = stmt.where(WorldProposal.kind.in_(kinds))
        if status is not None:
            stmt = stmt.where(WorldProposal.status == status.value)
        rows = self._session.scalars(
            stmt.order_by(
                WorldProposal.created_at if oldest_first else WorldProposal.created_at.desc(),
                WorldProposal.id,
            )
            .limit(limit)
            .offset(offset)
        ).all()
        return [_proposal_data(row) for row in rows]

    def was_proposed(self, workspace_id: uuid.UUID, identity: str) -> bool:
        """Whether the same fact was suggested before, decided on or not."""
        found = select(WorldProposal.id).where(
            WorldProposal.workspace_id == workspace_id,
            WorldProposal.payload["identity"].as_string() == identity,
        )
        return self._session.scalar(found.limit(1)) is not None

    def list_decided_proposals(self, workspace_id: uuid.UUID) -> list[ProposalData]:
        rows = self._session.scalars(
            select(WorldProposal).where(
                WorldProposal.workspace_id == workspace_id,
                WorldProposal.status.in_(
                    [ProposalStatus.ACCEPTED.value, ProposalStatus.REJECTED.value]
                ),
            )
        ).all()
        return [_proposal_data(row) for row in rows]

    def decide_proposal(
        self,
        workspace_id: uuid.UUID,
        proposal_id: uuid.UUID,
        *,
        accept: bool,
        decided_by: str,
        reason: str | None,
        fact_id: uuid.UUID | None,
        now: datetime,
        accepted_as: Mapping[str, Any] | None = None,
    ) -> ProposalData:
        """The proposal's single status transition (proposed -> decided).

        ``accepted_as`` is what a person made of it instead, kept beside what was suggested.
        """
        row = self._session.get(WorldProposal, proposal_id)
        if row is None or row.workspace_id != workspace_id:
            raise NotFoundError(f"no proposal {proposal_id}")
        changed = {"payload": {**row.payload, "accepted_as": accepted_as}} if accepted_as else {}
        # The status condition is in the UPDATE itself, so two concurrent
        # decisions cannot both win: the loser's rowcount is 0 and its
        # transaction (including any fact insert) rolls back as a 409.
        result = cast(
            "CursorResult[Any]",
            self._session.execute(
                update(WorldProposal)
                .where(
                    WorldProposal.id == proposal_id,
                    WorldProposal.workspace_id == workspace_id,
                    WorldProposal.status == ProposalStatus.PROPOSED.value,
                )
                .values(
                    status=(
                        ProposalStatus.ACCEPTED.value if accept else ProposalStatus.REJECTED.value
                    ),
                    decided_by=decided_by,
                    decided_at=now,
                    decision_reason=reason,
                    fact_id=fact_id,
                    updated_at=now,
                    **changed,
                )
            ),
        )
        if (result.rowcount or 0) != 1:
            raise ConflictError(f"proposal {proposal_id} was already decided")
        self._session.flush()
        self._session.refresh(row)
        return _proposal_data(row)

    def add_proposal_evidence(
        self, workspace_id: uuid.UUID, proposal_id: uuid.UUID, ref: str, *, now: datetime
    ) -> ProposalData:
        """Append ``ref`` to an open proposal's ``payload.evidence_refs`` (once)."""
        row = self._session.get(WorldProposal, proposal_id, with_for_update=True)
        if row is None or row.workspace_id != workspace_id:
            raise NotFoundError(f"no proposal {proposal_id}")
        if row.status != ProposalStatus.PROPOSED.value:
            raise ConflictError(f"proposal {proposal_id} was already decided")
        refs = list(row.payload.get("evidence_refs") or [])
        if ref not in refs:
            row.payload = {**row.payload, "evidence_refs": [*refs, ref]}
            row.updated_at = now
            self._session.flush()
        return _proposal_data(row)

    # --- merges -------------------------------------------------------- #

    def insert_merge(
        self,
        workspace_id: uuid.UUID,
        *,
        survivor_id: uuid.UUID,
        merged_id: uuid.UUID,
        actor: str,
        reason: str,
        now: datetime,
    ) -> MergeData:
        row = WorldEntityMerge(
            workspace_id=workspace_id,
            survivor_id=survivor_id,
            merged_id=merged_id,
            actor=actor,
            reason=reason,
            created_at=now,
            updated_at=now,
        )
        try:
            with self._session.begin_nested():
                self._session.add(row)
                self._session.flush()
        except IntegrityError as exc:
            raise ConflictError(f"entity {merged_id} already has a live merge") from exc
        return _merge_data(row)

    def get_merge(self, workspace_id: uuid.UUID, merge_id: uuid.UUID) -> MergeData | None:
        row = self._session.get(WorldEntityMerge, merge_id)
        if row is None or row.workspace_id != workspace_id:
            return None
        return _merge_data(row)

    def list_merges(self, workspace_id: uuid.UUID, *, as_of: datetime) -> list[MergeData]:
        """Merges live at ``as_of`` on the record clock (revert-aware)."""
        moment = ensure_utc(as_of)
        rows = self._session.scalars(
            select(WorldEntityMerge).where(
                WorldEntityMerge.workspace_id == workspace_id,
                WorldEntityMerge.created_at <= moment,
                or_(
                    WorldEntityMerge.reverted_at.is_(None),
                    WorldEntityMerge.reverted_at > moment,
                ),
            )
        ).all()
        return [_merge_data(row) for row in rows]

    def merge_history(self, workspace_id: uuid.UUID, *, limit: int, offset: int) -> list[MergeData]:
        """Every merge, the undone ones too, newest first."""
        rows = self._session.scalars(
            select(WorldEntityMerge)
            .where(WorldEntityMerge.workspace_id == workspace_id)
            .order_by(WorldEntityMerge.created_at.desc(), WorldEntityMerge.id)
            .limit(limit)
            .offset(offset)
        ).all()
        return [_merge_data(row) for row in rows]

    def revert_merge(
        self,
        workspace_id: uuid.UUID,
        merge_id: uuid.UUID,
        *,
        reverted_by: str,
        reason: str | None,
        now: datetime,
    ) -> MergeData:
        row = self._session.get(WorldEntityMerge, merge_id)
        if row is None or row.workspace_id != workspace_id:
            raise NotFoundError(f"no merge {merge_id}")
        result = cast(
            "CursorResult[Any]",
            self._session.execute(
                update(WorldEntityMerge)
                .where(
                    WorldEntityMerge.id == merge_id,
                    WorldEntityMerge.workspace_id == workspace_id,
                    WorldEntityMerge.reverted_at.is_(None),
                )
                .values(
                    reverted_at=now,
                    reverted_by=reverted_by,
                    revert_reason=reason,
                    updated_at=now,
                )
            ),
        )
        if (result.rowcount or 0) != 1:
            raise ConflictError(f"merge {merge_id} was already reverted")
        self._session.flush()
        self._session.refresh(row)
        return _merge_data(row)

    # --- decisions (append-only) --------------------------------------- #

    def insert_decision(
        self,
        workspace_id: uuid.UUID,
        *,
        title: str,
        outcome: str,
        actor: str,
        as_of: datetime,
        at: datetime,
        fact_ids: Sequence[uuid.UUID],
        links: Mapping[str, Any],
        now: datetime,
        key: str | None = None,
    ) -> DecisionData:
        row = WorldDecision(
            workspace_id=workspace_id,
            key=key,
            title=title,
            outcome=outcome,
            actor=actor,
            as_of=as_of,
            at=at,
            fact_ids=[str(fact_id) for fact_id in fact_ids],
            links=dict(links),
            created_at=now,
            updated_at=now,
        )
        self._session.add(row)
        self._session.flush()
        return _decision_data(row)

    def get_decision(self, workspace_id: uuid.UUID, decision_id: uuid.UUID) -> DecisionData | None:
        row = self._session.get(WorldDecision, decision_id)
        if row is None or row.workspace_id != workspace_id:
            return None
        return _decision_data(row)

    def decisions_about(self, workspace_id: uuid.UUID, prefix: str) -> list[DecisionData]:
        """The decisions whose key starts with ``prefix``, oldest first."""
        rows = self._session.scalars(
            select(WorldDecision)
            .where(
                WorldDecision.workspace_id == workspace_id,
                WorldDecision.key.startswith(prefix, autoescape=True),
            )
            .order_by(WorldDecision.created_at, WorldDecision.id)
        )
        return [_decision_data(row) for row in rows]

    # --- outcome feedback (append-only, spec J §2.5) -------------------- #

    def insert_feedback(
        self,
        workspace_id: uuid.UUID,
        *,
        fact_id: uuid.UUID,
        run_id: uuid.UUID,
        outcome: FeedbackOutcome,
        now: datetime,
    ) -> bool:
        """Append one feedback row; ``False`` when ``(run_id, fact_id)`` exists.

        Idempotency is the unique constraint, not a read-then-write race:
        the insert runs in a SAVEPOINT and a conflict resolves to ``False``
        (a replayed webhook writes nothing new).
        """
        row = WorldFactFeedback(
            workspace_id=workspace_id,
            fact_id=fact_id,
            run_id=run_id,
            outcome=outcome.value,
            created_at=now,
            updated_at=now,
        )
        try:
            with self._session.begin_nested():
                self._session.add(row)
                self._session.flush()
        except IntegrityError:
            return False
        return True

    def feedback_counts(
        self,
        workspace_id: uuid.UUID,
        fact_ids: Sequence[uuid.UUID],
        *,
        as_of: datetime | None = None,
    ) -> dict[uuid.UUID, tuple[int, int]]:
        """``fact_id -> (reinforced, weakened)`` for the facts that have rows (by ``as_of``)."""
        if not fact_ids:
            return {}
        rows = self._session.execute(
            select(
                WorldFactFeedback.fact_id,
                WorldFactFeedback.outcome,
                func.count(),
            )
            .where(
                WorldFactFeedback.workspace_id == workspace_id,
                WorldFactFeedback.fact_id.in_(list(fact_ids)),
                *([WorldFactFeedback.created_at <= as_of] if as_of is not None else []),
            )
            .group_by(WorldFactFeedback.fact_id, WorldFactFeedback.outcome)
        ).all()
        counts: dict[uuid.UUID, tuple[int, int]] = {}
        for fact_id, outcome, total in rows:
            reinforced, weakened = counts.get(fact_id, (0, 0))
            if outcome == FeedbackOutcome.REINFORCED.value:
                reinforced += int(total)
            else:
                weakened += int(total)
            counts[fact_id] = (reinforced, weakened)
        return counts

    def list_feedback(
        self,
        workspace_id: uuid.UUID,
        *,
        fact_id: uuid.UUID | None = None,
        run_id: uuid.UUID | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[FeedbackData]:
        stmt = select(WorldFactFeedback).where(WorldFactFeedback.workspace_id == workspace_id)
        if fact_id is not None:
            stmt = stmt.where(WorldFactFeedback.fact_id == fact_id)
        if run_id is not None:
            stmt = stmt.where(WorldFactFeedback.run_id == run_id)
        stmt = stmt.order_by(WorldFactFeedback.created_at, WorldFactFeedback.id)
        if limit is not None:
            stmt = stmt.limit(limit).offset(offset)
        return [
            FeedbackData(
                id=row.id,
                fact_id=row.fact_id,
                run_id=row.run_id,
                outcome=FeedbackOutcome(row.outcome),
                created_at=ensure_utc(row.created_at),
            )
            for row in self._session.scalars(stmt).all()
        ]


__all__ = ["DerivationRecord", "DropData", "WorldRepository"]
