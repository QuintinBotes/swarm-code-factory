"""Knowledge / retrieval models: KnowledgeSource, RetrievalChunk, RetrievalChunkPast.

``RetrievalChunk`` carries the hybrid-retrieval columns:
- ``embedding`` — pgvector ``Vector(EMBEDDING_DIM)`` (degrades to JSON on SQLite),
- ``tsv`` — Postgres ``tsvector`` for BM25/full-text (degrades to TEXT on SQLite).

The Postgres-only types are guarded via ``with_variant`` so the full metadata
still creates on SQLite for fast unit tests.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column, relationship

from scf_db.base import WorkspaceScopedModel, enum_type, json_type
from scf_db.models.enums import ChunkType, KnowledgeSourceKind, SyncMode

if TYPE_CHECKING:
    from scf_db.models.workspace import Workspace

# Embedding dimensionality. 1536 is a common default (e.g. OpenAI
# text-embedding-3-small); the knowledge-core tasks consume this constant.
EMBEDDING_DIM = 1536

# Chunk-type priority weights (spec: Chunk Types and Priority Weights table).
CHUNK_TYPE_WEIGHTS: dict[ChunkType, float] = {
    ChunkType.MARKDOWN: 1.0,
    ChunkType.CODE: 1.0,
    ChunkType.SUMMARY: 1.2,
    ChunkType.README: 1.3,
    ChunkType.SPEC: 1.4,
    ChunkType.POLICY: 1.5,
    ChunkType.MCP_RESOURCE: 1.0,
}


class KnowledgeSource(WorkspaceScopedModel):
    """An indexed knowledge source (repo, MCP server, document, URL)."""

    __tablename__ = "knowledge_source"

    kind: Mapped[KnowledgeSourceKind] = mapped_column(
        enum_type(KnowledgeSourceKind), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    uri: Mapped[str] = mapped_column(String(1024), nullable=False)
    repository_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("repository_connection.id", ondelete="CASCADE"),
        nullable=True,
    )
    mcp_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("mcp_connection.id", ondelete="CASCADE"),
        nullable=True,
    )
    sync_mode: Mapped[SyncMode] = mapped_column(
        enum_type(SyncMode), default=SyncMode.FULL, nullable=False
    )
    last_synced_at: Mapped[datetime | None] = mapped_column(nullable=True)
    #: The commit the index matches: cleared while a sync writes, unknown after one that
    #: failed or read a changed tree. A push re-indexes from here, or everything (#948).
    last_synced_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    freshness_sla_minutes: Mapped[int | None] = mapped_column(nullable=True)
    config: Mapped[dict[str, Any]] = mapped_column(json_type(), default=dict, nullable=False)
    # What the source holds, stored when a sync ends (#675): listing sources
    # must not aggregate every chunk. ``file_count`` is its distinct paths.
    chunk_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    embedded_chunk_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    file_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    newest_chunk_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # How often it is read again (#778), null for only by hand; when that next is; and how
    # many syncs in a row have failed, each of which doubles the wait.
    refresh_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    next_refresh_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failures: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    #: Its files that the file reader did not read, by path (#784), so that a sync doesn't ask
    #: for the same bytes again. Not loaded with the rest: only a sync needs it.
    refused_files: Mapped[dict[str, Any] | None] = mapped_column(
        json_type(), nullable=True, deferred=True
    )
    #: The first moment its documents can be searched at (#781): when it was added, or
    #: when keeping passages began, or the oldest one still kept.
    history_from: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=True
    )

    workspace: Mapped[Workspace] = relationship(back_populates="knowledge_sources")
    chunks: Mapped[list[RetrievalChunk]] = relationship(
        back_populates="source", cascade="all, delete-orphan"
    )


class _PassageColumns:
    """What a passage is made of, in the index and among the past ones."""

    knowledge_source_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("knowledge_source.id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_type: Mapped[ChunkType] = mapped_column(enum_type(ChunkType), nullable=False)
    weight: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    start_line: Mapped[int | None] = mapped_column(nullable=True)
    end_line: Mapped[int | None] = mapped_column(nullable=True)
    language: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    chunk_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata", json_type(), default=dict, nullable=False
    )
    # ``none_as_null`` on SQLite: without it Python ``None`` is stored as the
    # JSON literal ``'null'``, which passes ``isnot(None)`` and resurrected
    # unembedded rows as score-0.0 vector hits (dialect disagreement). No DDL
    # difference — the column type is unchanged.
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(EMBEDDING_DIM).with_variant(JSON(none_as_null=True), "sqlite"),
        nullable=True,
    )
    tsv: Mapped[str | None] = mapped_column(
        TSVECTOR().with_variant(Text(), "sqlite"), nullable=True
    )
    # Token length under ``scf_knowledge.text.tokenize``, maintained by the
    # store in the same transaction as the chunk write (spec J §2.5, ADR-0017).
    # Feeds exact Okapi BM25 document-length normalisation.
    token_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    #: A repository instruction file (``AGENTS.md``, ``CLAUDE.md``,
    #: ``.cursor/rules/*``) by path, set by the store on write (#524) so
    #: context assembly finds them through an index, not a path scan.
    is_instruction: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false(), nullable=False
    )


class RetrievalChunk(_PassageColumns, WorkspaceScopedModel):
    """An indexed, embedded, attributed chunk for hybrid retrieval."""

    __tablename__ = "retrieval_chunk"
    __table_args__ = (
        Index("ix_retrieval_chunk_source", "knowledge_source_id"),
        # GIN over the tsvector on Postgres (a plain index elsewhere).
        Index("ix_retrieval_chunk_tsv", "tsv", postgresql_using="gin"),
        # Context assembly's instruction lookup (#524): only flagged rows.
        Index(
            "ix_retrieval_chunk_instruction",
            "knowledge_source_id",
            postgresql_where=text("is_instruction"),
            sqlite_where=text("is_instruction"),
        ),
    )

    source: Mapped[KnowledgeSource] = relationship(back_populates="chunks")


class RetrievalChunkPast(_PassageColumns, WorkspaceScopedModel):
    """A document's passage as it was until ``gone_at``: a search at a past date reads it (#781).

    ``created_at`` is when the index got it. Only the store writes here, as it deletes.
    """

    __tablename__ = "retrieval_chunk_past"
    __table_args__ = (
        Index("ix_retrieval_chunk_past_source_path", "knowledge_source_id", "path"),
        Index("ix_retrieval_chunk_past_tsv", "tsv", postgresql_using="gin"),
        Index("ix_retrieval_chunk_past_gone", "workspace_id", "gone_at"),
    )

    gone_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    source: Mapped[KnowledgeSource] = relationship()


class RetrievalTermStat(WorkspaceScopedModel):
    """Per-workspace document frequency for one term (BM25 IDF input)."""

    __tablename__ = "retrieval_term_stats"
    __table_args__ = (
        UniqueConstraint("workspace_id", "term", name="uq_retrieval_term_stats_workspace_term"),
    )

    term: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    df: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class RetrievalWorkspaceStat(WorkspaceScopedModel):
    """Per-workspace corpus totals for BM25 (``N`` and average document length)."""

    __tablename__ = "retrieval_workspace_stats"
    __table_args__ = (
        UniqueConstraint("workspace_id", name="uq_retrieval_workspace_stats_workspace"),
    )

    chunk_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
