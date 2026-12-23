"""World-model tables — the append-only bitemporal fact ledger.

One row per claim about the world, carrying two clocks: the *world* interval
(``valid_from``/``valid_to`` + per-bound precision, when the claim was true)
and the *record* interval (``created_at``/``invalidated_at``, when SCF
believed it). ``world_fact`` rows are never updated except for the one-way
tombstone (``invalidated_at``/``invalidated_reason`` move from NULL to a value
exactly once) and a removal that blanks their words, and never deleted; a
Postgres trigger enforces it, and a
partial unique index on ``(workspace_id, dedup_key) WHERE invalidated_at IS
NULL`` makes a duplicate live fact impossible even under parallel ingest.
Evidence, extraction drops, derivations and decisions are append-only, again
but for a removal. On SQLite (the unit lane) the triggers
are no-ops and the repository layer is the guard: it exposes no update/delete
path for the append-only tables beyond the tombstone.

Enum-shaped columns are plain strings validated by ``scf_world`` (the domain
package depends on ``scf_db``, never the reverse). Foreign keys pointing into
append-only tables use ``CASCADE`` like ``Attestation`` (see its docstring for
the accepted tension: parent rows are never hard-deleted in practice).
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    DDL,
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    event,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql.expression import FromClause

from scf_db.base import (
    ERASING_SQL,
    WorkspaceScopedModel,
    attach_immutability_trigger,
    attach_truncate_trigger,
    json_type,
)
from scf_db.models.knowledge import EMBEDDING_DIM

#: Name of the plpgsql function guarding ``world_fact``.
_FACT_GUARD_FN = "forge_world_fact_guard"
#: The one guarding the other world tables that hold words.
_WORLD_GUARD_FN = "scf_world_guard"

#: What stands where removed words stood (#759).
REMOVED_TEXT = "[removed]"

#: What a removal leaves in a row, per append-only table: the only change the database allows
#: to it, and only once a ``world_removal`` row names it.
REMOVAL_BLANKS: dict[str, dict[str, Any]] = {
    "world_fact": {
        "phrase": REMOVED_TEXT,
        "predicate_key": None,
        "object_id": None,
        "value": REMOVED_TEXT,
        "value_norm": None,
        "qualifiers": {},
        "valid_from": None,
        "valid_from_precision": "unknown",
        "valid_to": None,
        "valid_to_precision": "unknown",
        "known_on": None,
        "known_on_precision": "unknown",
    },
    "world_evidence": {
        "quote": REMOVED_TEXT,
        "source_ref": REMOVED_TEXT,
        "doc_time": None,
        "document_id": None,
    },
    "world_extraction_drop": {"item": None, "source_ref": REMOVED_TEXT},
    "world_decision": {"title": REMOVED_TEXT, "outcome": REMOVED_TEXT, "links": {}},
    "world_entity_past": {"label": REMOVED_TEXT},
    "world_opinion": {"reason": REMOVED_TEXT},
}

#: ``world_fact``: DELETE raises, unless its workspace is being deleted. An UPDATE may
#: invalidate a live fact, once, or blank a fact that a ``world_removal`` row names, once.
#: Every other change raises.
FACT_GUARD_SQL = f"""
    CREATE OR REPLACE FUNCTION {_FACT_GUARD_FN}() RETURNS trigger AS $$
    DECLARE
        expected jsonb;
    BEGIN{ERASING_SQL}
        IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'world_fact is append-only';
        END IF;
        IF NEW.removed_at IS NOT DISTINCT FROM OLD.removed_at THEN
            IF OLD.invalidated_at IS NOT NULL THEN
                RAISE EXCEPTION 'world_fact %% is already invalidated', OLD.id;
            END IF;
            IF (to_jsonb(NEW) - 'invalidated_at' - 'invalidated_reason' - 'updated_at')
               IS DISTINCT FROM
               (to_jsonb(OLD) - 'invalidated_at' - 'invalidated_reason' - 'updated_at')
               OR NEW.invalidated_at IS NULL
            THEN
                RAISE EXCEPTION 'world_fact %% may only be invalidated', OLD.id;
            END IF;
            RETURN NEW;
        END IF;
        IF OLD.removed_at IS NOT NULL THEN
            RAISE EXCEPTION 'world_fact %% is already removed', OLD.id;
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM world_removal
            WHERE target_table = 'world_fact' AND target_id = OLD.id
        ) THEN
            RAISE EXCEPTION 'world_fact %% has no removal on record', OLD.id;
        END IF;
        expected := to_jsonb(OLD) || TG_ARGV[0]::jsonb || jsonb_build_object(
            'dedup_key', 'removed:' || OLD.id, 'removed_at', NEW.removed_at
        );
        IF OLD.invalidated_at IS NULL THEN
            expected := expected || jsonb_build_object(
                'invalidated_at', NEW.invalidated_at, 'invalidated_reason', 'removed'
            );
        END IF;
        IF (to_jsonb(NEW) - 'updated_at') IS DISTINCT FROM (expected - 'updated_at') THEN
            RAISE EXCEPTION 'world_fact %% may only be blanked', OLD.id;
        END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql;
"""

#: The others: DELETE raises likewise, and an UPDATE may only blank a row that is on record, once.
WORLD_GUARD_SQL = f"""
    CREATE OR REPLACE FUNCTION {_WORLD_GUARD_FN}() RETURNS trigger AS $$
    BEGIN{ERASING_SQL}
        IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'table %% is append-only and cannot be modified', TG_TABLE_NAME;
        END IF;
        IF to_jsonb(OLD) @> TG_ARGV[0]::jsonb THEN
            RAISE EXCEPTION '%% %% is already removed', TG_TABLE_NAME, OLD.id;
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM world_removal
            WHERE target_table = TG_TABLE_NAME AND target_id = OLD.id
        ) THEN
            RAISE EXCEPTION 'table %% is append-only: no removal of %% is on record',
                TG_TABLE_NAME, OLD.id;
        END IF;
        IF (to_jsonb(NEW) - 'updated_at')
           IS DISTINCT FROM ((to_jsonb(OLD) || TG_ARGV[0]::jsonb) - 'updated_at')
        THEN
            RAISE EXCEPTION 'table %% is append-only: %% may only be blanked',
                TG_TABLE_NAME, OLD.id;
        END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql;
"""


def world_guard_trigger_sql(table_name: str) -> str:
    """The trigger that holds a table of :data:`REMOVAL_BLANKS` to its one allowed change."""
    fact = table_name == "world_fact"
    return f"""
        CREATE TRIGGER {table_name}_{"tombstone" if fact else "immutable"}
        BEFORE UPDATE OR DELETE ON {table_name}
        FOR EACH ROW EXECUTE FUNCTION
        {_FACT_GUARD_FN if fact else _WORLD_GUARD_FN}('{json.dumps(REMOVAL_BLANKS[table_name])}');
        """


def _attach_world_guard(table: FromClause) -> None:
    """Guard a table of :data:`REMOVAL_BLANKS` on Postgres, through ``create_all`` and Alembic."""
    if not isinstance(table, Table):  # pragma: no cover - defensive, never hit
        raise TypeError("_attach_world_guard requires a mapped Table")
    fact = table.name == "world_fact"
    guard = FACT_GUARD_SQL if fact else WORLD_GUARD_SQL
    for sql in (guard, world_guard_trigger_sql(table.name)):
        event.listen(table, "after_create", DDL(sql).execute_if(dialect="postgresql"))
    trigger = f"{table.name}_{'tombstone' if fact else 'immutable'}"
    event.listen(
        table,
        "before_drop",
        DDL(f"DROP TRIGGER IF EXISTS {trigger} ON {table.name};").execute_if(dialect="postgresql"),
    )
    if fact:
        event.listen(
            table,
            "after_drop",
            DDL(f"DROP FUNCTION IF EXISTS {_FACT_GUARD_FN}();").execute_if(dialect="postgresql"),
        )


class WorldVocabularyImport(WorkspaceScopedModel):
    """A vocabulary someone imported, from a file or a pack (#787). The file isn't kept."""

    __tablename__ = "world_vocabulary_import"
    __table_args__ = (
        UniqueConstraint("workspace_id", "content_hash", name="uq_world_vocabulary_import_hash"),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    #: The SHA-256 of the file.
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str | None] = mapped_column(String(512), nullable=True)
    licence: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_user.id", ondelete="SET NULL"), nullable=True
    )


class WorldClass(WorkspaceScopedModel):
    """One declared class in the workspace's minimal ontology (editable)."""

    __tablename__ = "world_class"
    __table_args__ = (UniqueConstraint("workspace_id", "key", name="uq_world_class_workspace_key"),)

    #: The API token, ``^[a-z0-9_]{1,40}$`` (validated by ``scf_world``).
    key: Mapped[str] = mapped_column(String(40), nullable=False)
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    parent_keys: Mapped[list[Any]] = mapped_column(
        json_type(), default=list, server_default=text("'[]'"), nullable=False
    )
    disjoint_with: Mapped[list[Any]] = mapped_column(json_type(), default=list, nullable=False)
    iri: Mapped[str | None] = mapped_column(String(512), nullable=True)
    #: The import that added it, if one did.
    import_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("world_vocabulary_import.id", ondelete="SET NULL"), nullable=True
    )


class WorldRelation(WorkspaceScopedModel):
    """One declared relation: its kind, domain/range, and reasoning flags."""

    __tablename__ = "world_relation"
    __table_args__ = (
        UniqueConstraint("workspace_id", "key", name="uq_world_relation_workspace_key"),
    )

    key: Mapped[str] = mapped_column(String(40), nullable=False)
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    #: ``state`` | ``event`` | ``eternal``.
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    domain_class: Mapped[str | None] = mapped_column(String(40), nullable=True)
    #: A class key, or ``value`` for a literal range.
    range_class: Mapped[str | None] = mapped_column(String(40), nullable=True)
    functional: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    inverse_functional: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    transitive: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    symmetric: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    #: Never both ways at once, and never from a thing to itself (#768).
    asymmetric: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    irreflexive: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    #: What its values are: ``text`` | ``number`` | ``amount`` | ``date`` | ``boolean`` |
    #: ``choice`` (#769).
    value_type: Mapped[str] = mapped_column(
        String(16), default="text", server_default="text", nullable=False
    )
    value_unit: Mapped[str | None] = mapped_column(String(40), nullable=True)
    value_choices: Mapped[list[str]] = mapped_column(
        json_type(), default=list, server_default="[]", nullable=False
    )
    inverse_of: Mapped[str | None] = mapped_column(String(40), nullable=True)
    sub_property_of: Mapped[str | None] = mapped_column(String(40), nullable=True)
    iri: Mapped[str | None] = mapped_column(String(512), nullable=True)
    #: The import that added it, if one did.
    import_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("world_vocabulary_import.id", ondelete="SET NULL"), nullable=True
    )


class WorldEntity(WorkspaceScopedModel):
    """A named (or merely described) thing facts are about."""

    __tablename__ = "world_entity"
    __table_args__ = (
        Index("ix_world_entity_workspace_label", "workspace_id", "label"),
        Index("ix_world_entity_workspace_type", "workspace_id", "type_key"),
    )

    label: Mapped[str] = mapped_column(String(512), nullable=False)
    type_key: Mapped[str | None] = mapped_column(String(40), nullable=True)
    #: ``person`` is final and never overwritten by a model; ``model`` otherwise.
    type_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    described: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    described_in: Mapped[str | None] = mapped_column(String(512), nullable=True)


class WorldEntityPast(WorkspaceScopedModel):
    """What a thing was called and its kind until ``created_at``, when a person changed
    them (append-only)."""

    __tablename__ = "world_entity_past"
    __table_args__ = (Index("ix_world_entity_past_entity", "workspace_id", "entity_id"),)

    entity_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_entity.id", ondelete="CASCADE"), nullable=False
    )
    label: Mapped[str] = mapped_column(String(512), nullable=False)
    type_key: Mapped[str | None] = mapped_column(String(40), nullable=True)
    type_source: Mapped[str | None] = mapped_column(String(16), nullable=True)


class WorldFact(WorkspaceScopedModel):
    """One append-only, bitemporal claim (tombstone-only mutation)."""

    __tablename__ = "world_fact"
    __table_args__ = (
        CheckConstraint(
            "(object_id IS NOT NULL AND value IS NULL) "
            "OR (object_id IS NULL AND value IS NOT NULL)",
            name="world_fact_object_xor_value",
        ),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="world_fact_confidence_range"),
        CheckConstraint(
            # The explicit IS NOT NULL matters: with a NULL reason a bare
            # ``IN (...)`` is UNKNOWN, and a CHECK passes on UNKNOWN.
            "(invalidated_at IS NULL AND invalidated_reason IS NULL) "
            "OR (invalidated_at IS NOT NULL AND invalidated_reason IS NOT NULL "
            "AND invalidated_reason IN "
            "('superseded','retracted','underived','source_deleted','merged_away',"
            "'removed','unstated'))",
            name="world_fact_tombstone_pair",
        ),
        Index(
            "uq_world_fact_live_dedup",
            "workspace_id",
            "dedup_key",
            unique=True,
            postgresql_where=text("invalidated_at IS NULL"),
            sqlite_where=text("invalidated_at IS NULL"),
        ),
        Index("ix_world_fact_subject", "workspace_id", "subject_id"),
        Index("ix_world_fact_object", "workspace_id", "object_id"),
        Index("ix_world_fact_predicate", "workspace_id", "predicate_key"),
        Index("ix_world_fact_supersedes", "workspace_id", "supersedes_id"),
        Index("ix_world_fact_proposal_id", "proposal_id"),
    )

    subject_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_entity.id", ondelete="CASCADE"), nullable=False
    )
    #: The source phrase, verbatim-ish; the only predicate for ``open`` facts.
    phrase: Mapped[str] = mapped_column(String(512), nullable=False)
    #: The declared relation key for ``typed``/``derived`` facts, else NULL.
    predicate_key: Mapped[str | None] = mapped_column(String(40), nullable=True)
    object_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_entity.id", ondelete="CASCADE"), nullable=True
    )
    value: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: What ``value`` means, where its relation says what its values are (#769).
    value_norm: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"), nullable=True
    )
    #: ``open`` | ``typed`` | ``derived`` | ``memory``.
    layer: Mapped[str] = mapped_column(String(16), nullable=False)
    #: ``plan`` | ``requirement`` | ``condition``, or NULL for plain claims.
    mood: Mapped[str | None] = mapped_column(String(16), nullable=True)
    qualifiers: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    valid_from_precision: Mapped[str] = mapped_column(String(16), default="unknown", nullable=False)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    valid_to_precision: Mapped[str] = mapped_column(String(16), default="unknown", nullable=False)
    #: The day a document said it was so, when its start is unknown (#764).
    known_on: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    known_on_precision: Mapped[str] = mapped_column(
        String(16), default="unknown", server_default="unknown", nullable=False
    )
    end_derived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    end_after_period: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    #: ``document`` | ``person`` | ``agent`` | ``rule`` | ``mcp``.
    source_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    actor: Mapped[str] = mapped_column(String(255), nullable=False)
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_proposal.id", ondelete="CASCADE"), nullable=True
    )
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_fact.id", ondelete="CASCADE"), nullable=True
    )
    dedup_key: Mapped[str] = mapped_column(String(64), nullable=False)
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: ``superseded`` | ``retracted`` | ``underived`` | ``source_deleted`` |
    #: ``merged_away`` | ``removed`` | ``unstated``.
    invalidated_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: When its words were removed for good; ``world_removal`` says by whom and why.
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorldEvidence(WorkspaceScopedModel):
    """A verbatim quote backing a document fact (append-only)."""

    __tablename__ = "world_evidence"
    __table_args__ = (
        Index("ix_world_evidence_fact", "workspace_id", "fact_id"),
        # One reading of a document quotes a place once; rows without a document may repeat.
        Index(
            "uq_world_evidence_place",
            "fact_id",
            "document_id",
            "chunk_index",
            "start_offset",
            unique=True,
        ),
    )

    fact_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_fact.id", ondelete="CASCADE"), nullable=False
    )
    source_ref: Mapped[str] = mapped_column(String(512), nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    quote: Mapped[str] = mapped_column(Text, nullable=False)
    #: Server-computed offsets of ``quote`` within the chunk's text.
    start_offset: Mapped[int] = mapped_column(Integer, nullable=False)
    end_offset: Mapped[int] = mapped_column(Integer, nullable=False)
    doc_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The ``world_document`` it was read from. The key is in migration 0085 only, so that
    #: 0041 can still create this table before that one exists.
    document_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)


class WorldExtractionDrop(WorkspaceScopedModel):
    """One rejected extraction item with its coded reason (append-only)."""

    __tablename__ = "world_extraction_drop"
    __table_args__ = (Index("ix_world_drop_source", "workspace_id", "source_ref"),)

    source_ref: Mapped[str] = mapped_column(String(512), nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    item: Mapped[dict[str, Any] | None] = mapped_column(json_type(), nullable=True)


#: ``WorldDocument.deleted_by`` of a document that is gone from its source.
SYNC_ACTOR = "scf:sync"


class WorldDocument(WorkspaceScopedModel):
    """One version of a document that SCF reads for facts (#760)."""

    __tablename__ = "world_document"
    __table_args__ = (
        UniqueConstraint("workspace_id", "source_ref", "version", name="uq_world_document_version"),
        Index("ix_world_document_source", "knowledge_source_id", "status"),
    )

    #: The synced source it came from; null for a document handed to ``POST /world/ingest``.
    knowledge_source_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("knowledge_source.id", ondelete="SET NULL"), nullable=True
    )
    source_ref: Mapped[str] = mapped_column(String(512), nullable=False)
    path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    #: What a person or program that added it called it (#777); null for a synced one.
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: Who added it; null for a synced one.
    added_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: ``pending`` until an added document's text is in search, then ``done``, or ``failed``
    #: for a file that can't be read (#784); null for a synced one, which its sync puts there.
    index_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    index_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: ``title``, ``doc_time`` and ``actor`` of a document handed to ``POST /world/ingest`` that
    #: waits to be read in the background (#932); null once that has ended.
    handed: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    #: The text as read, credentials masked; null for one too long to read, or no longer kept.
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: When it was written, as it says itself or its caller did; never when it was synced (#764).
    doc_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    doc_date_precision: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: The words the date was read from; null when the caller gave it.
    doc_date_words: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: ``pending`` | ``running`` | ``done`` | ``failed`` | ``cancelled`` | ``waiting``
    #: (for the daily limit) | ``unread`` (added while its source is not read for facts).
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    pages: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    #: The statements it yielded and the items thrown out.
    facts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    drops: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: Totals over every attempt.
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(14, 8), default=Decimal(0), nullable=False)
    #: Set on every version of a document that was deleted, or is gone from its source.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The person who deleted it. For one gone from its source, null until its facts are
    #: withdrawn and ``SYNC_ACTOR`` from then on.
    deleted_by: Mapped[str | None] = mapped_column(String(255), nullable=True)


class KnowledgeUpload(WorkspaceScopedModel):
    """A part of an uploaded file, kept until the file reader has read the file (#784)."""

    __tablename__ = "knowledge_upload"
    __table_args__ = (UniqueConstraint("document_id", "part", name="uq_knowledge_upload_part"),)

    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_document.id", ondelete="CASCADE"), nullable=False
    )
    part: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The ending of the file's name, without the dot: how it is to be read.
    suffix: Mapped[str] = mapped_column(String(16), nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class WorldSpeaker(WorkspaceScopedModel):
    """The name a person gave to one speaker of one recording (#785). Nothing of the voice."""

    __tablename__ = "world_speaker"
    __table_args__ = (UniqueConstraint("document_id", "label", name="uq_world_speaker_label"),)

    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_document.id", ondelete="CASCADE"), nullable=False
    )
    #: As in the document's text: ``Speaker 2``.
    label: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    named_by: Mapped[str] = mapped_column(String(255), nullable=False)


class WorldAllowance(WorkspaceScopedModel):
    """What one daily limit has used on one UTC day (#760)."""

    __tablename__ = "world_allowance"
    __table_args__ = (
        UniqueConstraint("workspace_id", "bucket", "day", name="uq_world_allowance_day"),
    )

    #: ``source:<knowledge source id>``, or ``upkeep`` for the jobs that call a model.
    bucket: Mapped[str] = mapped_column(String(64), nullable=False)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    used: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class WorldConversation(WorkspaceScopedModel):
    """One person's chat with the world model (#774); nobody else reads it, an admin neither."""

    __tablename__ = "world_conversation"
    __table_args__ = (
        Index("ix_world_conversation_owner", "workspace_id", "user_id", "last_asked_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("app_user.id", ondelete="CASCADE"), nullable=False
    )
    #: Empty until the first question gives it one.
    title: Mapped[str] = mapped_column(String(200), default="", nullable=False)
    last_asked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WorldDatabase(WorkspaceScopedModel):
    """A person's own Postgres that may be asked about (#786). Its rows are never kept here."""

    __tablename__ = "world_database"
    __table_args__ = (UniqueConstraint("workspace_id", "name", name="uq_world_database_name"),)

    name: Mapped[str] = mapped_column(String(80), nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    database: Mapped[str] = mapped_column(String(255), nullable=False)
    username: Mapped[str] = mapped_column(String(255), nullable=False)
    #: The password's id in the vault.
    secret_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    #: ``verify-full`` | ``disable``.
    tls: Mapped[str] = mapped_column(String(16), nullable=False)
    #: The tables and columns an admin ticked, with their types and foreign keys.
    tables: Mapped[list[Any]] = mapped_column(json_type(), default=list, nullable=False)
    row_limit: Mapped[int] = mapped_column(Integer, default=200, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_user.id", ondelete="SET NULL"), nullable=True
    )
    #: A question is being asked until then: one at a time, without a lock on this row.
    asking_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorldDatabaseQuestion(WorkspaceScopedModel):
    """The words of one question to a database (#786).

    They are here and not in the audit entry, which names this row: a removal for good
    blanks them, and nothing can change an audit entry.
    """

    __tablename__ = "world_database_question"

    #: No foreign key: a question outlives its database, as its audit entry does.
    database_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False, index=True)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    #: What stood for ``$1``, ``$2`` and so on in the query.
    parameters: Mapped[list[str]] = mapped_column(json_type(), default=list, nullable=False)
    #: Why it was refused, which can repeat a word of the question.
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class WorldTableLink(WorkspaceScopedModel):
    """What a table of a connected database means in the vocabulary (#786)."""

    __tablename__ = "world_table_link"
    __table_args__ = (
        UniqueConstraint("database_id", "table_name", name="uq_world_table_link_table"),
    )

    database_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_database.id", ondelete="CASCADE"), nullable=False
    )
    #: ``schema.name``, as a question names it.
    table_name: Mapped[str] = mapped_column(String(255), nullable=False)
    #: The kind that each row is one of.
    type_key: Mapped[str] = mapped_column(String(40), nullable=False)
    #: The column with the thing's name.
    key_column: Mapped[str] = mapped_column(String(255), nullable=False)
    #: The relation that each of the other linked columns gives, by the column's name.
    columns: Mapped[dict[str, str]] = mapped_column(json_type(), default=dict, nullable=False)
    decided_by: Mapped[str] = mapped_column(String(255), nullable=False)
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_proposal.id", ondelete="SET NULL"), nullable=True
    )


class WorldMessage(WorkspaceScopedModel):
    """A question, or an answer with the sources it was shown with (#774)."""

    __tablename__ = "world_message"
    __table_args__ = (Index("ix_world_message_conversation", "conversation_id", "created_at"),)

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("world_conversation.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: ``user`` | ``assistant``.
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    #: What each number stood for when it was shown, so that an old answer still opens.
    sources: Mapped[list[dict[str, Any]]] = mapped_column(json_type(), default=list, nullable=False)
    #: The moment it is about: world time, and what was known by when. Null is now.
    at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The part of it that the person set; for the rest, the model chose. Asked again with.
    set_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    set_as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: ``running`` | ``done`` | ``stopped`` | ``failed``.
    status: Mapped[str] = mapped_column(String(16), default="done", nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The first answer to the same question.
    retry_of: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("world_message.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(14, 8), default=Decimal(0), nullable=False)


class WorldScenario(WorkspaceScopedModel):
    """A "what if" that a person tries on the facts (#783). Nothing in it is a fact.

    The workspace can open it; its owner or an admin changes it.
    """

    __tablename__ = "world_scenario"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("app_user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    #: World time: what follows is shown from this moment on.
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: Record time: it starts from the facts SCF knew then.
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: What really changed is told from this moment on.
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class WorldScenarioChange(WorkspaceScopedModel):
    """One thing a scenario changes, never what follows from it (#783)."""

    __tablename__ = "world_scenario_change"
    __table_args__ = (
        CheckConstraint(
            "action IN ('add','change','withdraw')", name="world_scenario_change_action"
        ),
        Index("ix_world_scenario_change_scenario", "scenario_id", "position"),
    )

    scenario_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_scenario.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    #: ``add`` | ``change`` | ``withdraw``.
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    #: The fact it changes or withdraws. No foreign key: a fact is never deleted.
    fact_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    #: What it says instead; empty for a withdrawal, and once its words were removed for good.
    payload: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)


class WorldJob(WorkspaceScopedModel):
    """One kind of upkeep of a workspace's world model, run in the background (#762)."""

    __tablename__ = "world_job"
    __table_args__ = (UniqueConstraint("workspace_id", "kind", name="uq_world_job_kind"),)

    #: One of ``scf_world.jobs.JOB_KINDS``.
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    #: When the world model last changed; the job is due while this is after ``ran_at``.
    dirty_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: When the last run was claimed; null when it has to be run again.
    ran_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Totals over every run.
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(14, 8), default=Decimal(0), nullable=False)


class WorldPhraseLink(WorkspaceScopedModel):
    """What a phrase, or a word for a kind, means in the vocabulary (#762)."""

    __tablename__ = "world_phrase_link"
    __table_args__ = (
        CheckConstraint("kind IN ('relation','class')", name="world_phrase_link_kind"),
        CheckConstraint("state IN ('active','stale')", name="world_phrase_link_state"),
        UniqueConstraint("workspace_id", "kind", "phrase_norm", name="uq_world_phrase_link_phrase"),
    )

    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    phrase_norm: Mapped[str] = mapped_column(String(512), nullable=False)
    #: The key of the relation or class.
    target_key: Mapped[str] = mapped_column(String(40), nullable=False)
    #: The phrase says it the other way round: "is owned by" for ``owns``.
    inverse: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    #: A hash of the target as it was when the link was made.
    target_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    #: ``active`` | ``stale`` (its target changed since). Both work.
    state: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    #: The person who decided it, or ``scf:link`` for words equal to the vocabulary's own.
    decided_by: Mapped[str] = mapped_column(String(255), nullable=False)
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_proposal.id", ondelete="SET NULL"), nullable=True
    )


class WorldFactLink(WorkspaceScopedModel):
    """A fact in a document's words, and the one in the vocabulary's it gave (append-only)."""

    __tablename__ = "world_fact_link"
    __table_args__ = (
        UniqueConstraint("open_fact_id", "typed_fact_id", name="uq_world_fact_link_pair"),
        Index("ix_world_fact_link_typed", "workspace_id", "typed_fact_id"),
        Index("ix_world_fact_link_typed_fact_id", "typed_fact_id"),
    )

    open_fact_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_fact.id", ondelete="CASCADE"), nullable=False
    )
    typed_fact_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_fact.id", ondelete="CASCADE"), nullable=False
    )
    #: The ``world_phrase_link`` it came from, which may have been undone since: no key.
    phrase_link_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)


class WorldCheck(WorkspaceScopedModel):
    """A question already answered, so that nothing is judged or suggested twice (#762)."""

    __tablename__ = "world_check"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('phrase','vocabulary','pair','fact','conflict')", name="world_check_kind"
        ),
        UniqueConstraint("workspace_id", "kind", "key", name="uq_world_check_key"),
        Index("ix_world_check_proposal_id", "proposal_id"),
    )

    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    #: A hash of what was judged.
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    verdict: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_proposal.id", ondelete="SET NULL"), nullable=True
    )
    #: The person who decided it; null while it is only the model's answer.
    decided_by: Mapped[str | None] = mapped_column(String(255), nullable=True)


class WorldRule(WorkspaceScopedModel):
    """A rule a person wrote: what follows for things of a kind when conditions hold (#770)."""

    __tablename__ = "world_rule"
    __table_args__ = (UniqueConstraint("workspace_id", "key", name="uq_world_rule_key"),)

    key: Mapped[str] = mapped_column(String(40), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    #: ``{class, when, then, include_plans}``, as ``scf_world.rules.RuleDefinition`` reads it.
    definition: Mapped[dict[str, Any]] = mapped_column(json_type(), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    #: Why its last run gave nothing: a limit, or a vocabulary that changed under it.
    problem: Mapped[str | None] = mapped_column(Text, nullable=True)


class WorldEntityVector(WorkspaceScopedModel):
    """What a thing is like, in numbers, to find the things that may be the same (#765)."""

    __tablename__ = "world_entity_vector"
    __table_args__ = (
        Index(
            "ix_world_entity_vector_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ).ddl_if(dialect="postgresql"),
    )

    entity_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("world_entity.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    #: A hash of the name, kind and facts it was last compared with; empty until it was.
    text_hash: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    #: Null when no embedder was configured: it was compared by its names only.
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIM).with_variant(JSON(none_as_null=True), "sqlite"), nullable=True
    )


class WorldProposal(WorkspaceScopedModel):
    """Something suggested, awaiting a person's decision."""

    __tablename__ = "world_proposal"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('fact','link','merge','vocabulary','withdraw')", name="world_proposal_kind"
        ),
        Index("ix_world_proposal_status", "workspace_id", "status"),
        Index("ix_world_proposal_fact_id", "fact_id"),
    )

    #: ``fact`` | ``link`` | ``merge`` | ``vocabulary`` | ``withdraw``.
    kind: Mapped[str] = mapped_column(String(16), default="fact", nullable=False)
    #: For a fact the statement (name- or id-based), as submitted; else what its kind needs.
    payload: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)
    #: ``proposed`` | ``accepted`` | ``rejected`` (transitions exactly once).
    status: Mapped[str] = mapped_column(String(16), default="proposed", nullable=False)
    proposer_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    proposer: Mapped[str] = mapped_column(String(255), nullable=False)
    rationale: Mapped[str] = mapped_column(Text, default="", nullable=False)
    #: The shadow governance verdict: ``{decision, threshold, reasons}``.
    gate: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)
    decided_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    fact_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey(
            "world_fact.id",
            ondelete="CASCADE",
            use_alter=True,
            name="fk_world_proposal_fact_id_world_fact",
        ),
        nullable=True,
    )
    #: When a person took back what SCF accepted by itself, or decided otherwise on one it left
    #: as a check (#767).
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorldAutoAccept(WorkspaceScopedModel):
    """Whether SCF accepts one kind of suggestion by itself (#767); no row means no.

    A table of its own, for what ``Workspace.settings`` holds is written as a whole: saving
    another setting could undo that the kind was just switched off.
    """

    __tablename__ = "world_auto_accept"
    __table_args__ = (
        CheckConstraint("kind IN ('fact','link')", name="world_auto_accept_kind"),
        UniqueConstraint("workspace_id", "kind", name="uq_world_auto_accept_kind"),
    )

    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    #: The admin who switched it on or off last, and when.
    set_by: Mapped[str] = mapped_column(String(255), nullable=False)
    set_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: When and why it switched itself off since.
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    stopped_why: Mapped[str | None] = mapped_column(Text, nullable=True)


class WorldOpinion(WorkspaceScopedModel):
    """What a model thought of a suggestion, before a person decided it (append-only, #766)."""

    __tablename__ = "world_opinion"
    __table_args__ = (
        CheckConstraint(
            "verdict IN ('accept','reject','unsure','none')", name="world_opinion_verdict"
        ),
    )

    proposal_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("world_proposal.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    #: ``none``: the model gave no answer that could be read, or a person decided first.
    verdict: Mapped[str] = mapped_column(String(16), nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    model: Mapped[str] = mapped_column(String(255), nullable=False)


class WorldEntityMerge(WorkspaceScopedModel):
    """``merged_id`` was merged into ``survivor_id`` (revert stamps once)."""

    __tablename__ = "world_entity_merge"
    __table_args__ = (
        Index(
            "uq_world_merge_live_merged",
            "workspace_id",
            "merged_id",
            unique=True,
            postgresql_where=text("reverted_at IS NULL"),
            sqlite_where=text("reverted_at IS NULL"),
        ),
        Index("ix_world_merge_survivor", "workspace_id", "survivor_id"),
    )

    survivor_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_entity.id", ondelete="CASCADE"), nullable=False
    )
    merged_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_entity.id", ondelete="CASCADE"), nullable=False
    )
    actor: Mapped[str] = mapped_column(String(255), nullable=False)
    reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    reverted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reverted_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    revert_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class WorldDerivation(WorkspaceScopedModel):
    """The proof of a derived fact: the rule and its premises (append-only)."""

    __tablename__ = "world_derivation"
    __table_args__ = (
        Index("ix_world_derivation_fact", "workspace_id", "fact_id"),
        Index("ix_world_derivation_fact_id", "fact_id"),
    )

    fact_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_fact.id", ondelete="CASCADE"), nullable=False
    )
    #: ``symmetric`` | ``inverse`` | ``sub_property`` | ``transitive``.
    #: One of the vocabulary's rules, or ``rule:<key>`` for a person's (#770).
    rule: Mapped[str] = mapped_column(String(64), nullable=False)
    premise_ids: Mapped[list[Any]] = mapped_column(json_type(), default=list, nullable=False)


class WorldDecision(WorkspaceScopedModel):
    """A recorded decision and the facts it rested on (append-only)."""

    __tablename__ = "world_decision"
    __table_args__ = (UniqueConstraint("workspace_id", "key", name="uq_world_decision_key"),)

    #: What the decision is about, such as ``spec:<id>:v<version>``: recorded once (#775).
    key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    outcome: Mapped[str] = mapped_column(Text, default="", nullable=False)
    actor: Mapped[str] = mapped_column(String(255), nullable=False)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    fact_ids: Mapped[list[Any]] = mapped_column(json_type(), default=list, nullable=False)
    links: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)


class WorldDecisionDue(WorkspaceScopedModel):
    """A decision that was made and still has to be recorded; gone once it is (#775)."""

    __tablename__ = "world_decision_due"
    __table_args__ = (UniqueConstraint("workspace_id", "key", name="uq_world_decision_due_key"),)

    #: The :attr:`WorldDecision.key` it will have.
    key: Mapped[str] = mapped_column(String(128), nullable=False)
    spec_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    #: Ids, moments and who decided; never what a fact says.
    payload: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)


class WorldFactFeedback(WorkspaceScopedModel):
    """One run outcome against one referenced fact (append-only, spec J §2.5).

    Written when the PR of the run that consumed the fact is closed:
    ``reinforced`` when merged, ``weakened`` otherwise. At most one row per
    ``(run_id, fact_id)`` — a replayed webhook writes nothing new. Feeds the
    effective-confidence computation on read; never stored on the fact.
    """

    __tablename__ = "world_fact_feedback"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('reinforced','weakened')",
            name="world_fact_feedback_outcome",
        ),
        UniqueConstraint("run_id", "fact_id", name="uq_world_fact_feedback_run_fact"),
        Index("ix_world_fact_feedback_fact", "workspace_id", "fact_id"),
    )

    fact_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("world_fact.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("agent_run.id", ondelete="CASCADE"), nullable=False
    )
    #: ``reinforced`` | ``weakened``.
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)


class WorldRemoval(WorkspaceScopedModel):
    """One row whose words were removed for good: what, by whom and why, never the words (#759).

    The database lets a row of :data:`REMOVAL_BLANKS` be blanked only once this exists.
    """

    __tablename__ = "world_removal"
    __table_args__ = (
        CheckConstraint(
            "reason_kind IN ('personal_data','agreement_ended','added_by_mistake','other')",
            name="world_removal_reason_kind",
        ),
        UniqueConstraint("target_table", "target_id", name="uq_world_removal_target"),
    )

    #: One per press of the button: the rows removed together.
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    target_table: Mapped[str] = mapped_column(String(64), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    actor: Mapped[str] = mapped_column(String(255), nullable=False)
    reason_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    #: Keyed hashes that keep the words from coming back (see ``scf_knowledge.removed``).
    fingerprints: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)


# Postgres: the tables that hold words may be blanked once; the rest are append-only.
for _guarded in (
    WorldFact,
    WorldEvidence,
    WorldExtractionDrop,
    WorldDecision,
    WorldEntityPast,
    WorldOpinion,
):
    _attach_world_guard(_guarded.__table__)
attach_immutability_trigger(WorldDerivation.__table__)
attach_immutability_trigger(WorldFactFeedback.__table__)
attach_immutability_trigger(WorldRemoval.__table__)
attach_immutability_trigger(WorldFactLink.__table__)
for _append_only in (
    WorldFact,
    WorldEvidence,
    WorldExtractionDrop,
    WorldDerivation,
    WorldDecision,
    WorldEntityPast,
    WorldFactFeedback,
    WorldRemoval,
    WorldFactLink,
    WorldOpinion,
):
    attach_truncate_trigger(_append_only.__table__)


__all__ = [
    "REMOVED_TEXT",
    "KnowledgeUpload",
    "WorldAllowance",
    "WorldAutoAccept",
    "WorldCheck",
    "WorldClass",
    "WorldConversation",
    "WorldDecision",
    "WorldDerivation",
    "WorldDocument",
    "WorldEntity",
    "WorldEntityMerge",
    "WorldEntityPast",
    "WorldEvidence",
    "WorldExtractionDrop",
    "WorldFact",
    "WorldFactFeedback",
    "WorldFactLink",
    "WorldJob",
    "WorldMessage",
    "WorldOpinion",
    "WorldPhraseLink",
    "WorldProposal",
    "WorldRelation",
    "WorldRemoval",
    "WorldSpeaker",
    "WorldTableLink",
]
