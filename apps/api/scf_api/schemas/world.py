"""Request/response schemas for the ``/world`` router (world model)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from scf_world import (
    ClassDef,
    FeedbackOutcome,
    Layer,
    Mood,
    RelationDef,
    RelationKind,
    StatementInput,
    ValueType,
)
from scf_world.removal import MAX_OPTIONAL
from scf_world.rules import RuleDefinition
from scf_world.service import MAX_INGEST_CHARS
from scf_world.vocabulary_file import MAX_BYTES, MAX_ENTRIES


class StatementIn(BaseModel):
    """A claim as callers state it: entities by id or by name.

    ``valid_from``/``valid_to`` take ``YYYY``, ``YYYY-MM``, ``YYYY-MM-DD``
    (also ``YYYY-Qn`` and ``YYYY-Wnn``) or a full ISO-8601 instant (precision comes from
    the form); omitted
    means unknown/open.
    """

    model_config = ConfigDict(populate_by_name=True)

    subject_id: uuid.UUID | None = None
    subject: str | None = None
    subject_type: str | None = None
    phrase: str = Field(min_length=1)
    predicate_key: str | None = None
    object_id: uuid.UUID | None = None
    object_name: str | None = Field(default=None, alias="object")
    object_type: str | None = None
    value: str | None = None
    layer: Layer | None = None
    mood: Mood | None = None
    qualifiers: dict[str, Any] = Field(default_factory=dict)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    valid_from: str | None = None
    valid_to: str | None = None

    def to_input(self) -> StatementInput:
        return StatementInput(
            phrase=self.phrase,
            subject_id=self.subject_id,
            subject_name=self.subject,
            subject_type=self.subject_type,
            predicate_key=self.predicate_key,
            object_id=self.object_id,
            object_name=self.object_name,
            object_type=self.object_type,
            value=self.value,
            layer=self.layer,
            mood=self.mood,
            qualifiers=dict(self.qualifiers),
            confidence=self.confidence,
            valid_from_text=self.valid_from,
            valid_to_text=self.valid_to,
        )


class EvidenceOut(BaseModel):
    id: uuid.UUID
    source_ref: str
    chunk_index: int
    quote: str
    start_offset: int
    end_offset: int
    doc_time: datetime | None = None
    #: The version of a document it was read from (``GET /world/documents/{id}``), if any.
    document_id: uuid.UUID | None = None


class FactTextOut(BaseModel):
    """What a fact says, in words."""

    fact_id: uuid.UUID
    subject_id: uuid.UUID
    text: str


class WhyOut(BaseModel):
    #: ``symmetric``, ``inverse``, ``sub_property`` or ``transitive``; null when the fact was
    #: stated, not worked out.
    rule: str | None
    premises: list[FactTextOut]


class FactOut(BaseModel):
    id: uuid.UUID
    subject_id: uuid.UUID
    phrase: str
    predicate_key: str | None
    object_id: uuid.UUID | None
    value: str | None
    #: What ``value`` means, where its relation says what its values are (#769):
    #: ``{"type": "unread"}`` when the words don't fit it.
    value_norm: dict[str, Any] | None = None
    #: That in one way of writing, in the relation's unit; null when there is none.
    value_shown: str | None = None
    layer: str
    mood: str | None
    qualifiers: dict[str, Any]
    confidence: float
    #: Confidence as read now (spec J §2.5): memory decay + outcome
    #: feedback applied on read; ``confidence`` above stays the stored value.
    effective_confidence: float
    valid_from: datetime | None
    valid_from_precision: str
    valid_to: datetime | None
    valid_to_precision: str
    #: For a fact whose start nobody knows: the day a document said it was so. It holds from
    #: then on; before, SCF doesn't know. It is not when the fact started (``valid_from``).
    known_on: datetime | None
    known_on_precision: str
    end_derived: bool
    end_after_period: bool
    source_kind: str
    actor: str
    proposal_id: uuid.UUID | None
    supersedes_id: uuid.UUID | None
    recorded_at: datetime
    invalidated_at: datetime | None
    invalidated_reason: str | None
    #: When its words were removed for good, and the kind of reason given (#759).
    removed_at: datetime | None = None
    removed_reason: str | None = None
    evidence: list[EvidenceOut] = Field(default_factory=list)
    #: How documents put it, for a fact that a link gave (reads only).
    words: list[str] = Field(default_factory=list)
    #: How it was worked out from other facts (reads only).
    why: WhyOut | None = None


class FactWriteOut(FactOut):
    created: bool


class FactListOut(BaseModel):
    items: list[FactOut]
    #: The things in the facts, by their id.
    things: dict[uuid.UUID, NeighbourOut]
    #: The ``offset`` (over MCP, the ``cursor``) of the next page; null on the last one.
    next_cursor: int | None


class RemovalFactOut(BaseModel):
    """A fact as the person removing it reads it."""

    id: uuid.UUID
    subject: str
    phrase: str
    target: str


class RemovalPreviewOut(BaseModel):
    """What removing a fact for good takes with it (#759)."""

    facts: list[RemovalFactOut]
    #: Other facts with the same value, or that lose a quote: removed only when asked.
    optional: list[RemovalFactOut]
    #: The rows that change, by table.
    counts: dict[str, int]
    #: Stands for all of it: sent back, so that nothing else is removed.
    digest: str


class RemovalIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason_kind: Literal["personal_data", "agreement_ended", "added_by_mistake", "other"]
    #: The optional facts to remove too.
    also_fact_ids: list[uuid.UUID] = Field(default_factory=list, max_length=MAX_OPTIONAL)
    digest: str


class RemovalOut(BaseModel):
    id: uuid.UUID
    fact_ids: list[uuid.UUID]
    counts: dict[str, int]


class FeedbackOut(BaseModel):
    run_id: uuid.UUID
    outcome: FeedbackOutcome


class FeedbackListOut(BaseModel):
    items: list[FeedbackOut]


class EntityOut(BaseModel):
    id: uuid.UUID
    label: str
    type_key: str | None
    type_source: str | None
    described: bool
    described_in: str | None
    created_at: datetime


class EntityListOut(BaseModel):
    items: list[EntityOut]
    limit: int
    offset: int


class EntityHitOut(EntityOut):
    names: list[str]
    #: Facts about it or naming it, its own names aside.
    fact_count: int


class EntityHitsOut(BaseModel):
    items: list[EntityHitOut]
    total: int
    #: The ``cursor`` of the next page; null on the last one.
    next_cursor: int | None


class NeighbourOut(BaseModel):
    id: uuid.UUID
    label: str
    type_key: str | None


class PathFactOut(BaseModel):
    fact_id: uuid.UUID
    subject_id: uuid.UUID
    phrase: str
    predicate_key: str | None
    object_id: uuid.UUID


class PathStepOut(BaseModel):
    start: NeighbourOut
    end: NeighbourOut
    #: Up to five; a fact may run either way.
    facts: list[PathFactOut]


class PathsOut(BaseModel):
    paths: list[list[PathStepOut]]
    #: ``facts``, ``time`` or ``paths`` (more than asked for) when that limit was hit, so
    #: there may be paths this answer leaves out.
    limit_hit: str | None


class EntityProfileOut(BaseModel):
    entity: EntityOut
    resolved_id: uuid.UUID
    names: list[str]
    facts: list[FactOut]
    object_of: list[FactOut]
    #: The other things in the facts, by the id the fact gives. A merged thing is given as
    #: the one it became.
    neighbours: dict[uuid.UUID, NeighbourOut]
    #: Facts, at either end, whose ``known_on`` is after ``at``: SCF doesn't know whether they
    #: were so at that moment.
    unknown: list[FactOut]


class ChangeOut(BaseModel):
    kind: str
    fact_id: uuid.UUID
    occurred_at: datetime
    reason: str | None = None
    #: The value before and after; a thing is given by its name.
    old_value: str | None
    new_value: str | None
    fact: FactOut


class ChangesOut(BaseModel):
    items: list[ChangeOut]
    #: The things in the facts, by the id the fact gives. A merged thing is given as the
    #: one it became.
    things: dict[uuid.UUID, NeighbourOut]
    #: The ``cursor`` of the next page; null on the last one.
    next_cursor: int | None


class TimelineFactOut(FactOut):
    #: ``replaced`` or ``withdrawn`` when it no longer stands; ``plan``, ``requirement`` or
    #: ``condition`` when that is what it is; or else ``current``, ``upcoming`` or ``ended``.
    state: str
    #: False when SCF doesn't know when it was so.
    dated: bool


class TimelineOut(BaseModel):
    items: list[TimelineFactOut]
    things: dict[uuid.UUID, NeighbourOut]
    next_cursor: int | None


class IngestIn(BaseModel):
    source_ref: str = Field(min_length=1)
    title: str = ""
    #: Bounded (422 past it): one model call per page.
    text: str = Field(max_length=MAX_INGEST_CHARS)
    doc_time: datetime | None = None


class IngestOut(BaseModel):
    source_ref: str
    chunks: int
    facts_created: int
    duplicates: int
    entities_created: int
    drops: int
    drops_by_reason: dict[str, int]
    fact_ids: list[uuid.UUID]
    #: Facts that only the version of the document before this one stated.
    facts_withdrawn: int


class IngestQueuedOut(BaseModel):
    """A document of more than one page is read in the background (#932).

    Poll ``GET /world/documents/{document_id}`` until ``status`` is ``done`` or ``failed``.
    """

    source_ref: str
    document_id: uuid.UUID
    status: str
    pages: int


class DocumentOut(BaseModel):
    """One version of a document read for facts (#760); never its text."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    knowledge_source_id: uuid.UUID | None
    source_ref: str
    path: str | None
    #: What it was called by who added it (#777); null for a synced one, known by its path.
    title: str | None
    #: ``pending`` until an added document is in search, then ``done``; null for a synced one.
    index_state: str | None
    index_error: str | None
    version: int
    #: When the document says it was written, how exactly, and the words it was read from.
    doc_date: datetime | None
    doc_date_precision: str | None
    doc_date_words: str | None
    status: str
    error: str | None
    attempts: int
    next_attempt_at: datetime | None
    pages: int
    facts: int
    drops: int
    model: str | None
    input_tokens: int
    output_tokens: int
    cost_usd: float
    created_at: datetime
    #: When the document was deleted, or was gone from its source.
    deleted_at: datetime | None
    #: Whether a person can bring it back: one deleted it, at most 30 days ago.
    can_restore: bool = False


class DocumentListOut(BaseModel):
    items: list[DocumentOut]
    #: The ``offset`` of the next page; null on the last one.
    next_cursor: int | None = None


class DocumentFactOut(RemovalFactOut):
    """A fact read from a document, as a person reads it."""

    subject_id: uuid.UUID


class DocumentPageOut(DocumentOut):
    """One version of a document, with its text and what SCF read in any version of it."""

    #: Null when it is no longer kept, or when its MCP connection does not share it now.
    text: str | None
    read_facts: list[DocumentFactOut]
    #: Who speaks, for a recording: ``Speaker 1`` and the name a person gave, or null.
    speakers: dict[str, str | None]


class SpeakerIn(BaseModel):
    """``PUT /world/documents/{id}/speakers/{label}``: who it is; null takes the name away."""

    name: str | None = Field(max_length=200)


class DocumentChangeOut(BaseModel):
    """A document that was deleted or brought back, with the facts that went or came back."""

    document: DocumentOut
    fact_ids: list[uuid.UUID]


class DropOut(BaseModel):
    id: uuid.UUID
    source_ref: str
    reason: str
    #: The words it was read from, or else what went wrong.
    text: str
    #: What was made of them, when that much could be read.
    statement: str | None
    created_at: datetime


class DropListOut(BaseModel):
    items: list[DropOut]
    #: The ``offset`` of the next page; null on the last one.
    next_cursor: int | None


class ProposalIn(StatementIn):
    """A proposed fact plus its rationale.

    No proposer_kind: provenance comes from the authenticated principal, never the caller. And
    no verdict: the opinion on it is SCF's own (#766), so one that is sent is ignored.
    """

    rationale: str = ""


class OpinionOut(BaseModel):
    """SCF's opinion on a suggestion. Before a person decided, only that there is one."""

    #: ``accept``, ``reject``, ``unsure``, or ``none`` when the model gave no answer.
    verdict: str | None = None
    confidence: float | None = None
    reason: str = ""


class ProposalThingOut(BaseModel):
    """One of two things that may be the same, with its first facts."""

    id: uuid.UUID
    label: str
    type_key: str | None
    names: list[str]
    facts: list[ProposalThingFactOut]


class ProposalThingFactOut(BaseModel):
    text: str
    quotes: list[str]


class ProposalOut(BaseModel):
    id: uuid.UUID
    kind: str
    payload: dict[str, Any]
    status: str
    proposer_kind: str
    #: The person, the person the agent worked for, or an agent key's id or a job's name.
    proposer: str
    #: The name or email of ``proposer`` when it is a person.
    proposer_name: str | None
    rationale: str
    #: What the gate would have done; empty until a person decided, so it can't sway them.
    gate: dict[str, Any]
    #: Null when SCF has none, or has it off.
    opinion: OpinionOut | None
    decided_by: str | None
    decided_by_name: str | None
    decided_at: datetime | None
    decision_reason: str | None
    fact_id: uuid.UUID | None
    created_at: datetime
    #: SCF accepted it by itself (#767); ``gate`` has the numbers that rested on.
    automatic: bool
    #: When a person took that back, or decided otherwise on one that was left as a check.
    reversed_at: datetime | None
    #: For words to link or add: how many facts use them, and quotes that do (lists only).
    uses: int | None = None
    quotes: list[str] = Field(default_factory=list)
    #: The fact it is about, in words, for a suggestion to withdraw one (lists only).
    about: FactTextOut | None = None
    #: The two things a suggested merge is about, the one that stays first (lists only).
    things: list[ProposalThingOut] = Field(default_factory=list)


class AgreementOut(BaseModel):
    """How often people decided a kind of suggestion as SCF's opinion and gate would have."""

    kind: str
    #: Suggestions the gate would have accepted that a person decided, of the latest 200.
    n: int
    agreed: int
    #: With 95% confidence people agree at least this often; null when ``n`` is 0.
    bound: float | None
    #: Often enough, over enough decisions, for an admin to let SCF accept them by itself.
    meets_bar: bool
    #: The same for those it would have rejected; they don't count for the bar.
    rejects: int
    rejects_agreed: int


class AgreementListOut(BaseModel):
    items: list[AgreementOut]


class AutoAcceptOut(BaseModel):
    """Whether SCF accepts one kind of suggestion by itself, and what that rests on (#767)."""

    kind: str
    enabled: bool
    #: As in ``AgreementOut``: what the switch rests on.
    n: int
    agreed: int
    bound: float | None
    meets_bar: bool
    #: How many of its decisions people reversed in the last 7 days; the second stops it.
    reversed: int
    #: When and why it switched itself off, until an admin sets it again.
    stopped_at: datetime | None
    stopped_why: str | None


class AutoAcceptListOut(BaseModel):
    items: list[AutoAcceptOut]


class AutoAcceptIn(BaseModel):
    #: ``fact`` or ``link``; a person always decides on the other kinds.
    kind: str
    enabled: bool


class ProposalListOut(BaseModel):
    items: list[ProposalOut]


class ProposalDecisionIn(BaseModel):
    accept: bool
    reason: str | None = None
    #: For a link: accept it, but to this relation or kind, or in this direction.
    target_key: str | None = None
    inverse: bool | None = None


class ProposalDecisionOut(BaseModel):
    proposal: ProposalOut
    fact: FactOut | None = None


class OneOfManyIn(BaseModel):
    proposal_id: uuid.UUID
    accept: bool
    reason: str | None = None


class DecideManyIn(BaseModel):
    decisions: list[OneOfManyIn] = Field(min_length=1, max_length=100)


class OneOfManyOut(BaseModel):
    """How one of the decisions went: decided, or why not."""

    proposal_id: uuid.UUID
    decided: bool
    error: str | None
    #: The proposal as it is now; null when it could not be decided.
    proposal: ProposalOut | None


class DecideManyOut(BaseModel):
    items: list[OneOfManyOut]


class QueueOut(BaseModel):
    """How much waits for a person, by queue (#771)."""

    #: Facts to add or withdraw.
    suggestions: int
    duplicates: int
    #: Words to link, or to add to the vocabulary.
    links: int
    contradictions: int
    #: Stated facts with a confidence under 0.6.
    doubtful: int
    failed_readings: int


class WorldJobOut(BaseModel):
    """Work on the world model in the background (#771)."""

    model_config = ConfigDict(from_attributes=True)

    #: ``document`` (a reading), ``upkeep`` (a job over the whole model) or ``sync``.
    kind: Literal["document", "upkeep", "sync"]
    id: uuid.UUID
    name: str
    state: Literal["running", "failed", "waiting", "cancelled"]
    reason: str | None
    #: What it has cost so far; null for a sync, which is not measured.
    cost_usd: float | None
    since: datetime
    next_attempt_at: datetime | None
    can_retry: bool
    can_cancel: bool


class WorldJobsOut(BaseModel):
    items: list[WorldJobOut]
    next_cursor: int | None


class ActivityOut(BaseModel):
    """One change to the world model, from the audit log: never a fact's words."""

    id: uuid.UUID
    #: Such as ``world.fact_asserted``.
    action: str
    #: The person's name, or null when SCF did it.
    actor: str | None
    created_at: datetime
    #: The thing it was about, as it is called now.
    thing_id: uuid.UUID | None
    thing: str | None


class ActivityListOut(BaseModel):
    items: list[ActivityOut]
    next_cursor: int | None


class PhraseLinkOut(BaseModel):
    """What a phrase, or a word for a kind, in documents means in the vocabulary."""

    id: uuid.UUID
    #: ``relation`` or ``class``.
    kind: str
    phrase: str
    target_key: str
    #: The phrase says the relation the other way round.
    inverse: bool
    state: str
    #: Who decided it; ``scf:link`` for the vocabulary's own words.
    decided_by: str
    decided_by_name: str | None
    created_at: datetime


class PhraseLinksOut(BaseModel):
    items: list[PhraseLinkOut]


class PhraseLinkUndoneOut(BaseModel):
    """A link taken back, and how many facts and kinds of things went with it."""

    link: PhraseLinkOut
    facts_withdrawn: int
    things_changed: int


class EntityEditIn(BaseModel):
    """A thing's new name, its new kind, or both. What is left out stays."""

    label: str | None = Field(default=None, min_length=1, max_length=512)
    type_key: str | None = None


class RetractIn(BaseModel):
    """Why a person withdraws a fact, kept in the audit record. No free text: people would
    type the words of the fact into it, and a removal has to find those (spec 11.6)."""

    reason: Literal["not_true", "not_in_source", "repeated", "other"]


class MergeIn(BaseModel):
    survivor_id: uuid.UUID
    merged_id: uuid.UUID
    reason: str = ""


class RevertIn(BaseModel):
    reason: str | None = None


class MergeOut(BaseModel):
    id: uuid.UUID
    survivor_id: uuid.UUID
    survivor_label: str
    merged_id: uuid.UUID
    merged_label: str
    actor: str
    #: The name or email of ``actor``.
    actor_name: str | None
    reason: str
    created_at: datetime
    reverted_at: datetime | None
    reverted_by: str | None
    reverted_by_name: str | None
    revert_reason: str | None


class MergeListOut(BaseModel):
    items: list[MergeOut]
    #: The ``offset`` of the next page; null on the last one.
    next_cursor: int | None


class ViolationOut(BaseModel):
    predicate_key: str
    subject_id: uuid.UUID
    object_id: uuid.UUID | None
    value: str | None
    asserted_fact_id: uuid.UUID
    rule: str
    premise_ids: list[uuid.UUID]
    detail: str


class DeriveOut(BaseModel):
    created: int
    invalidated: int
    capped: list[str]
    violations: list[ViolationOut]


class ConflictOut(BaseModel):
    #: Stands for it while its facts stay as they are: dismissing takes it.
    key: str
    kind: str
    predicate_key: str | None
    subject_id: uuid.UUID | None
    object_id: uuid.UUID | None
    fact_ids: list[uuid.UUID]
    facts: list[FactTextOut]
    detail: str


class ConflictsOut(BaseModel):
    items: list[ConflictOut]


class ClassEditIn(BaseModel):
    label: str = Field(min_length=1, max_length=255)
    parent_keys: list[str] = Field(default_factory=list)
    #: One parent, as it was before there could be several.
    parent_key: str | None = None
    disjoint_with: list[str] = Field(default_factory=list)
    iri: str | None = Field(default=None, max_length=512)

    def to_definition(self, key: str) -> ClassDef:
        parents = [*self.parent_keys, *([self.parent_key] if self.parent_key else [])]
        return ClassDef(
            key=key,
            label=self.label,
            parent_keys=tuple(dict.fromkeys(parents)),
            disjoint_with=tuple(dict.fromkeys(self.disjoint_with)),
            iri=self.iri,
        )


class ClassIn(ClassEditIn):
    key: str


class ClassOut(BaseModel):
    id: uuid.UUID | None = None
    key: str
    label: str
    parent_keys: list[str]
    #: The first of ``parent_keys``.
    parent_key: str | None
    disjoint_with: list[str]
    iri: str | None


class ClassesOut(BaseModel):
    items: list[ClassOut]


class RelationEditIn(BaseModel):
    label: str = Field(min_length=1, max_length=255)
    kind: RelationKind
    domain_class: str | None = None
    range_class: str | None = None
    functional: bool = False
    inverse_functional: bool = False
    transitive: bool = False
    symmetric: bool = False
    #: Never both ways at once.
    asymmetric: bool = False
    #: Never from a thing to itself.
    irreflexive: bool = False
    #: What its values are; ``value_unit`` is the one an amount is given and shown in.
    value_type: ValueType = ValueType.TEXT
    value_unit: str | None = Field(default=None, max_length=40)
    value_choices: list[Annotated[str, Field(max_length=100)]] = Field(
        default_factory=list, max_length=100
    )
    inverse_of: str | None = None
    sub_property_of: str | None = None
    iri: str | None = Field(default=None, max_length=512)

    def to_definition(self, key: str) -> RelationDef:
        return RelationDef(
            key=key, **{name: getattr(self, name) for name in RelationEditIn.model_fields}
        )


class RelationIn(RelationEditIn):
    key: str


class RelationOut(BaseModel):
    id: uuid.UUID | None = None
    key: str
    label: str
    kind: str
    domain_class: str | None
    range_class: str | None
    functional: bool
    inverse_functional: bool
    transitive: bool
    symmetric: bool
    asymmetric: bool
    irreflexive: bool
    value_type: ValueType
    value_unit: str | None
    value_choices: list[str]
    inverse_of: str | None
    sub_property_of: str | None
    iri: str | None


class RelationsOut(BaseModel):
    items: list[RelationOut]


class EntryRef(BaseModel):
    """A kind (``class``) or a relation, by its key."""

    entry: Literal["class", "relation"]
    key: str = Field(max_length=40)


class VocabularyFileIn(BaseModel):
    """A file a person chose. Its text goes to the file reader, and isn't kept."""

    name: str = Field(min_length=1, max_length=255, pattern=r"^[^\x00-\x1f\x7f]*$")
    format: Literal["turtle", "xml", "json-ld"]
    content: str = Field(min_length=1, max_length=MAX_BYTES)


class VocabularyPreviewIn(BaseModel):
    """What to import: a pack by its key, or a file."""

    pack: str | None = None
    file: VocabularyFileIn | None = None

    @model_validator(mode="after")
    def _one(self) -> Self:
        if (self.pack is None) == (self.file is None):
            raise ValueError("give a pack or a file")
        return self


class VocabularyImportIn(VocabularyPreviewIn):
    #: The preview's ``version``. When the vocabulary changed since, nothing is imported.
    version: str = Field(max_length=64)
    #: The entries that differ and that a person wants as the file has them.
    use_theirs: list[EntryRef] = Field(default_factory=list, max_length=MAX_ENTRIES)


class NewEntryOut(BaseModel):
    entry: Literal["class", "relation"]
    theirs: ClassOut | RelationOut


class DifferentEntryOut(NewEntryOut):
    mine: ClassOut | RelationOut


class UnusedOut(BaseModel):
    what: str
    count: int


class VocabularyPreviewOut(BaseModel):
    """What an import would do. Nothing has changed yet."""

    name: str
    source: str | None
    licence: str | None
    version: str
    #: Whether this same file was imported before. What is missing since is in ``new``.
    already_imported: bool
    new: list[NewEntryOut]
    different: list[DifferentEntryOut]
    #: What the file says that SCF has no place for.
    unused: list[UnusedOut]
    #: The other files it builds on. SCF doesn't fetch them.
    imports: list[str]


class VocabularyImportOut(BaseModel):
    id: uuid.UUID
    name: str
    source: str | None
    licence: str | None
    created_by: uuid.UUID | None
    created_at: datetime
    #: How many of the kinds and relations it added are still here.
    entries: int


class VocabularyImportsOut(BaseModel):
    items: list[VocabularyImportOut]
    #: Whether a person's own file can be imported here, or only a pack.
    files: bool


class VocabularyPackOut(BaseModel):
    key: str
    name: str
    source: str | None
    licence: str | None
    kinds: list[str]
    relations: list[str]
    imported: bool


class VocabularyPacksOut(BaseModel):
    items: list[VocabularyPackOut]


class LogicRuleOut(BaseModel):
    rule: str
    text: str


class RuleOut(BaseModel):
    """A rule a person wrote (#770)."""

    id: uuid.UUID
    key: str
    name: str
    definition: dict[str, Any]
    enabled: bool
    version: int
    #: Why its last run gave nothing: a limit, or a vocabulary that changed under it.
    problem: str | None


class RuleListOut(BaseModel):
    items: list[RuleOut]


class RulePreviewIn(BaseModel):
    definition: RuleDefinition
    #: The rule this would replace, if there is one.
    key: str | None = None


class RuleEditIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    definition: RuleDefinition
    enabled: bool = False


class RuleIn(RuleEditIn):
    key: str


class RuleMatchOut(BaseModel):
    """A thing that meets a rule, and the facts that made it so."""

    rule: str
    thing: NeighbourOut
    facts: list[FactTextOut]


class RuleMatchesOut(BaseModel):
    items: list[RuleMatchOut]
    total: int
    #: Things of the kind that nobody can say it of, such as an amount in another currency.
    unclear: int
    #: Why there are none, or not of every rule: a limit, or a rule that can't run any more.
    problem: str | None
    next_cursor: int | None


class RulesOut(BaseModel):
    kinds: list[ClassOut]
    relations: list[RelationOut]
    logic: list[LogicRuleOut]
    own: list[RuleOut]


class VocabularyProblemOut(BaseModel):
    #: ``loop``, ``missing``, ``inverse``, ``contradiction`` or ``unused``.
    problem: str
    #: ``class`` or ``relation``.
    entry: str
    key: str
    detail: str


class VocabularyCheckOut(BaseModel):
    items: list[VocabularyProblemOut]


class DecisionIn(BaseModel):
    title: str = Field(min_length=1)
    outcome: str = ""
    fact_ids: list[uuid.UUID]
    links: dict[str, Any] = Field(default_factory=dict)
    as_of: datetime | None = None
    at: datetime | None = None


class DecisionOut(BaseModel):
    id: uuid.UUID
    title: str
    outcome: str
    actor: str
    as_of: datetime
    at: datetime
    fact_ids: list[uuid.UUID]
    links: dict[str, Any]
    created_at: datetime


class DriftItemOut(BaseModel):
    fact_id: uuid.UUID
    status: str
    reason: str | None = None
    superseded_by: uuid.UUID | None = None


class DriftOut(BaseModel):
    decision_id: uuid.UUID
    drifted: bool
    items: list[DriftItemOut]


#: Where :class:`RunLessonsSettings` lives in ``workspace.settings`` (#400).
RUN_LESSONS_SETTING = "run_lessons"


class UpkeepSettings(BaseModel):
    """How many model calls a day may be spent on keeping the world model up (#762)."""

    model_config = ConfigDict(extra="forbid")

    #: 0, the default, is off.
    calls_per_day: int = Field(default=0, ge=0, le=100_000)


class RunLessonsSettings(BaseModel):
    """Whether finished runs that learned the hard way propose memory lessons (#400)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


__all__ = [
    "RUN_LESSONS_SETTING",
    "ChangeOut",
    "ChangesOut",
    "ClassEditIn",
    "ClassIn",
    "ClassOut",
    "ClassesOut",
    "ConflictOut",
    "ConflictsOut",
    "DecisionIn",
    "DecisionOut",
    "DeriveOut",
    "DriftItemOut",
    "DriftOut",
    "EntityListOut",
    "EntityOut",
    "EntityProfileOut",
    "EvidenceOut",
    "FactListOut",
    "FactOut",
    "FactWriteOut",
    "IngestIn",
    "IngestOut",
    "IngestQueuedOut",
    "MergeIn",
    "MergeOut",
    "PhraseLinkOut",
    "PhraseLinkUndoneOut",
    "PhraseLinksOut",
    "ProposalDecisionIn",
    "ProposalDecisionOut",
    "ProposalIn",
    "ProposalListOut",
    "ProposalOut",
    "ProposalThingFactOut",
    "ProposalThingOut",
    "RelationEditIn",
    "RelationIn",
    "RelationOut",
    "RelationsOut",
    "RevertIn",
    "RunLessonsSettings",
    "StatementIn",
    "UpkeepSettings",
    "ViolationOut",
    "VocabularyCheckOut",
    "VocabularyProblemOut",
]
