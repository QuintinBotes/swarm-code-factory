"""Deleting a document and undoing it, and following the deletions of a sync (#761).

Every function here works in the caller's transaction and leaves the commit to it.
Deleting concerns all the versions of a document; its rows stay, so that the next sync
leaves it out.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.orm import Session

from scf_contracts.dtos import Chunk
from scf_db.models import KnowledgeSource, RetrievalChunk, RetrievalChunkPast
from scf_db.models.world import SYNC_ACTOR, WorldDocument
from scf_knowledge.chunking import chunk_file, chunk_markdown
from scf_knowledge.mcp_chunking import McpResourceChunker, McpResourceSnapshot
from scf_knowledge.web_sources import read_by_fetcher
from scf_world.documents import pages_per_day
from scf_world.ledger import ConflictError, FactData, InvalidatedReason
from scf_world.removal import passages
from scf_world.service import WorldModelService
from scf_world.time import ensure_utc

#: How long a deleted document keeps its text, and can be brought back.
UNDO_FOR = timedelta(days=30)


def versions_of(
    session: Session, document: WorldDocument, *, locked: bool = False
) -> list[WorldDocument]:
    """Every version of ``document``, newest first."""
    stmt = (
        select(WorldDocument)
        .where(
            WorldDocument.workspace_id == document.workspace_id,
            WorldDocument.source_ref == document.source_ref,
        )
        .order_by(WorldDocument.version.desc())
        .execution_options(populate_existing=True)
    )
    return list(session.scalars(stmt.with_for_update() if locked else stmt))


def _deleted_by_sync(document: WorldDocument) -> bool:
    return document.deleted_at is not None and document.deleted_by in (None, SYNC_ACTOR)


def can_restore(document: WorldDocument, *, now: datetime) -> bool:
    """Whether a person can bring it back: a person deleted it, and not too long ago."""
    return (
        document.deleted_at is not None
        and not _deleted_by_sync(document)
        and ensure_utc(document.deleted_at) >= now - UNDO_FOR
    )


def delete_document(
    world: WorldModelService, document: WorldDocument, *, actor: str
) -> list[FactData]:
    """Take a document out of search and withdraw what only it states; the facts withdrawn."""
    session = world.session
    world.repository.lock_names(document.workspace_id)
    rows = versions_of(session, document, locked=True)
    if rows[0].deleted_at is not None:
        raise ConflictError("this document was deleted already")
    now = world._now()
    for row in rows:
        row.deleted_at, row.deleted_by = now, actor
        if row.status != "done":
            row.status, row.lease_until = "cancelled", None
    session.flush()
    if document.knowledge_source_id is not None and document.path is not None:
        store, source_id = passages(world), str(document.knowledge_source_id)
        store.delete_source_paths(source_id, [document.path])
        store.refresh_counts(source_id)
    return world.withdraw_read_from(
        document.workspace_id, document.source_ref, reason=InvalidatedReason.SOURCE_DELETED
    )


def restore_document(world: WorldModelService, document: WorldDocument) -> list[FactData]:
    """Bring a document that a person deleted back, with its facts; the facts asserted."""
    session = world.session
    world.repository.lock_names(document.workspace_id)
    rows = versions_of(session, document, locked=True)
    since = rows[0].deleted_at
    if since is None:
        raise ConflictError("this document is not deleted")
    if _deleted_by_sync(rows[0]):
        raise ConflictError(
            "this document is gone from its source; it returns when its source has it again"
        )
    if not can_restore(rows[0], now=world._now()):
        raise ConflictError(f"a document can be brought back for {UNDO_FOR.days} days")
    _undelete(rows)
    source = session.get(KnowledgeSource, document.knowledge_source_id)
    if rows[0].status == "pending" and not pages_per_day(source.config if source else None):
        rows[0].status = "unread"
    session.flush()
    text = next((row.text for row in rows if row.text is not None), None)
    if text is not None:
        index_document(world, document, text)
        for row in rows:
            if row.text is not None:  # a file may still wait to be read
                row.index_state = row.index_state and "done"
    return world.assert_again(document.workspace_id, document.source_ref, since=since)


def _undelete(rows: Sequence[WorldDocument]) -> None:
    for row in rows:
        row.deleted_at = row.deleted_by = None
    if rows[0].status == "cancelled" and rows[0].text is not None:  # it was not read yet
        rows[0].status, rows[0].attempts, rows[0].next_attempt_at = "pending", 0, None
        rows[0].error = None


def index_document(world: WorldModelService, document: WorldDocument, text: str) -> None:
    """Put a document's text in the search index, as its source's sync would."""
    if document.knowledge_source_id is None or document.path is None:
        return
    chunks: list[Chunk]
    source = world.session.get(KnowledgeSource, document.knowledge_source_id)
    if source is not None and read_by_fetcher(source):
        chunks = McpResourceChunker().chunk(
            McpResourceSnapshot(
                uri=document.path, content=text, connection_slug="", mime_type="text/markdown"
            )
        )
    elif document.path.startswith("mcp://"):
        slug, _, uri = document.path.removeprefix("mcp://").partition("/")
        chunks = McpResourceChunker().chunk(
            McpResourceSnapshot(
                uri=uri, content=text, connection_slug=slug, mime_type="text/markdown"
            )
        )
    elif document.title is not None:  # added by hand: known by its title, kept by its path
        chunks = [
            chunk.model_copy(
                update={
                    "path": document.path,
                    "metadata": {**chunk.metadata, "title": document.title},
                }
            )
            for chunk in chunk_markdown(document.title, text)
        ]
    else:
        chunks = chunk_file(document.path, text)
        if document.path.startswith("issues/"):  # what a tracker's items are known by
            chunks = [chunk.model_copy(update={"language": None}) for chunk in chunks]
    store, source_id = passages(world), str(document.knowledge_source_id)
    if store.index(source_id, chunks).errors:
        raise RuntimeError("the document could not be put in the search index")
    store.delete_stale(source_id, {document.path: [chunk.content_hash or "" for chunk in chunks]})
    store.refresh_counts(source_id)


# --- what a sync found gone ------------------------------------------------ #


def changed_by_syncs(session: Session) -> list[uuid.UUID]:
    """The newest version of each document that a sync found gone, or found again, since."""
    in_search = (
        select(RetrievalChunk.id)
        .where(
            RetrievalChunk.knowledge_source_id == WorldDocument.knowledge_source_id,
            RetrievalChunk.path == WorldDocument.path,
        )
        .exists()
    )
    rows = session.execute(
        select(WorldDocument.workspace_id, WorldDocument.source_ref, WorldDocument.id)
        .join(KnowledgeSource, KnowledgeSource.id == WorldDocument.knowledge_source_id)
        .where(
            WorldDocument.deleted_at.is_not(None),
            or_(WorldDocument.deleted_by.is_(None), WorldDocument.deleted_by == SYNC_ACTOR),
            or_(
                and_(WorldDocument.deleted_by.is_(None), ~in_search),
                # While the sync that found it gone still runs, its passages may be there yet.
                and_(in_search, KnowledgeSource.last_synced_at > WorldDocument.deleted_at),
            ),
        )
        .order_by(WorldDocument.version)
    ).all()
    return list({(row[0], row[1]): row[2] for row in rows}.values())


def follow_sync(
    world: WorldModelService, document: WorldDocument
) -> tuple[str, list[FactData]] | None:
    """Withdraw the facts of a document gone from its source, or state them again.

    ``"deleted"`` or ``"restored"``, and the facts; ``None`` when it was done already.
    """
    session = world.session
    world.repository.lock_names(document.workspace_id)
    rows = versions_of(session, document, locked=True)
    since = rows[0].deleted_at
    if since is None or not _deleted_by_sync(rows[0]):
        return None
    in_search = session.scalar(
        select(RetrievalChunk.id)
        .where(
            RetrievalChunk.knowledge_source_id == document.knowledge_source_id,
            RetrievalChunk.path == document.path,
        )
        .limit(1)
    )
    if in_search is None:
        if rows[0].deleted_by is not None:
            return None
        for row in rows:
            row.deleted_at, row.deleted_by = since, SYNC_ACTOR
        session.flush()
        return "deleted", world.withdraw_read_from(
            document.workspace_id, document.source_ref, reason=InvalidatedReason.SOURCE_DELETED
        )
    _undelete(rows)
    if rows[0].text is None:  # kept no longer: to be read as if it were new
        rows[0].content_hash = ""
    session.flush()
    return "restored", world.assert_again(document.workspace_id, document.source_ref, since=since)


def forget_deleted(session: Session, *, now: datetime) -> None:
    """Blank the text and name of documents deleted too long ago to be brought back.

    What a person deleted can then not be searched at a past date either (#781).
    """
    session.execute(
        delete(RetrievalChunkPast)
        .where(
            select(WorldDocument.id)
            .where(
                WorldDocument.knowledge_source_id == RetrievalChunkPast.knowledge_source_id,
                WorldDocument.path == RetrievalChunkPast.path,
                WorldDocument.deleted_at < now - UNDO_FOR,
                WorldDocument.deleted_by != SYNC_ACTOR,
            )
            .exists()
        )
        .execution_options(synchronize_session=False)
    )
    session.execute(
        update(WorldDocument)
        .where(
            WorldDocument.deleted_at < now - UNDO_FOR,
            or_(WorldDocument.text.is_not(None), WorldDocument.title.is_not(None)),
        )
        .values(text=None, title=None)
        .execution_options(synchronize_session=False)
    )


__all__ = [
    "UNDO_FOR",
    "can_restore",
    "changed_by_syncs",
    "delete_document",
    "follow_sync",
    "forget_deleted",
    "index_document",
    "restore_document",
    "versions_of",
]
