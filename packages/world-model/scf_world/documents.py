"""The documents of synced sources, waiting to be read for facts (#760).

Every function here works in the caller's transaction and leaves the commit to it.
A row is claimed by a conditional UPDATE that sets a lease, so no lock is held while
a document is read and a claim whose lease has passed can be taken again.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import (
    ColumnElement,
    CursorResult,
    Text,
    Update,
    and_,
    false,
    func,
    or_,
    select,
    true,
    update,
)
from sqlalchemy import cast as cast_
from sqlalchemy.orm import Session, aliased

from scf_contracts.redaction import redact_secrets
from scf_db.models import KnowledgeSource, RetrievalChunk, RetrievalChunkPast
from scf_db.models.enums import ChunkType, KnowledgeSourceKind
from scf_db.models.world import WorldDocument, WorldEvidence, WorldFact
from scf_knowledge.allowance import pages_per_day as pages_per_day
from scf_knowledge.allowance import reserve as reserve
from scf_knowledge.allowance import used_today as used_today
from scf_knowledge.removed import RemovalKey, Removals
from scf_knowledge.stores import still_shared
from scf_world.extraction import table_row
from scf_world.reading import split_pages
from scf_world.time import DocumentDate

#: Longest document that is read.
MAX_DOCUMENT_CHARS = 200_000
#: The wait before each retry of a failed reading; after the last one it is ``failed``.
RETRY_AFTER = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=25))
#: How long a claimed document belongs to the reader that claimed it.
LEASE = timedelta(minutes=35)

#: Why a document waits for tomorrow, and why one is not read that an admin stopped (#771).
LIMIT_REACHED = "the daily limit is reached"
CANCELLED = "an admin cancelled it"

#: How many versions of a document keep their text, where its source does not say.
VERSIONS_KEPT = 5

#: Read of what a source syncs; code and commits never are.
_TEXT_SUFFIXES = (
    ".md",
    ".mdx",
    ".markdown",
    ".txt",
    ".rst",
    ".adoc",
    ".pdf",
    ".docx",
    ".pptx",
    ".xlsx",
    ".csv",
    ".png",
    ".jpg",
    ".jpeg",
    ".tif",
    ".tiff",
)
_MCP_TEXT = (None, "text/markdown", "text/x-markdown", "text/plain", "text/html")


def versions_kept(config: Mapping[str, Any] | None) -> int:
    """How many versions of each of a source's documents keep their text."""
    world = (config or {}).get("world")
    kept = world.get("versions_kept") if isinstance(world, Mapping) else None
    return kept if type(kept) is int and kept > 0 else VERSIONS_KEPT


def sources_read(session: Session) -> dict[uuid.UUID, int]:
    """Every source that is switched on, with its daily limit."""
    rows = session.execute(select(KnowledgeSource.id, KnowledgeSource.config)).all()
    return {source_id: pages for source_id, config in rows if (pages := pages_per_day(config))}


# --- queueing -------------------------------------------------------------- #


def _is_document(path: str, chunk_type: ChunkType, language: str | None) -> bool:
    if chunk_type is ChunkType.MCP_RESOURCE:
        return language in _MCP_TEXT
    if language is None:  # a tracker item: an issue, a pull request or a commit
        return path.startswith("issues/")
    if language != "markdown":  # what the sync calls everything that is not code
        return False
    return chunk_type in (ChunkType.README, ChunkType.SPEC, ChunkType.POLICY) or (
        chunk_type is ChunkType.MARKDOWN and path.lower().endswith(_TEXT_SUFFIXES)
    )


def _source_documents(session: Session, source_id: uuid.UUID) -> list[tuple[str, str]]:
    """``(path, text)`` of every document ``source_id`` holds, newest first.

    The text is put back together from the pieces the index keeps, without the header
    line each piece repeats.
    """
    # shortcut: reads all the source's pieces; by changed path once sources are too big for it.
    rows = session.execute(
        select(
            RetrievalChunk.path,
            RetrievalChunk.chunk_type,
            RetrievalChunk.language,
            RetrievalChunk.content,
            RetrievalChunk.updated_at,
            RetrievalChunk.start_line,
            RetrievalChunk.end_line,
            RetrievalChunk.chunk_metadata,
        )
        .join(KnowledgeSource, KnowledgeSource.id == RetrievalChunk.knowledge_source_id)
        .where(
            RetrievalChunk.knowledge_source_id == source_id,
            still_shared(RetrievalChunk),
            RetrievalChunk.chunk_type.not_in((ChunkType.CODE, ChunkType.SUMMARY)),
        )
    ).all()
    pieces: dict[str, list[Any]] = {}
    for row in rows:
        if row.path and _is_document(row.path, row.chunk_type, row.language):
            pieces.setdefault(row.path, []).append(row)

    documents: list[tuple[datetime, str, str]] = []
    for path, of_path in pieces.items():
        of_path.sort(
            key=lambda p: (
                p.start_line or 0,
                (p.chunk_metadata or {}).get("chunk_index", 0),
                p.end_line or 0,
            )
        )
        bodies: list[str] = []
        header = None
        at = ""
        for piece in of_path:
            first, _, body = piece.content.partition("\n")
            repeated = first == header or first.startswith(path)
            bodies.append(body if repeated else piece.content)
            header = first
            if (mark := _mark(piece.chunk_metadata or {})) != at:
                at = mark
                bodies.insert(-1, mark)
        text = "\n\n".join(body.strip("\n") for body in bodies)
        if text.strip():
            documents.append((max(piece.updated_at for piece in of_path), path, text))
    documents.sort(key=lambda doc: doc[0], reverse=True)
    return [(path, text) for _, path, text in documents]


def _clock(seconds: int) -> str:
    return f"{seconds // 3_600}:{seconds // 60 % 60:02}:{seconds % 60:02}"


def _mark(place: Mapping[str, Any]) -> str:
    """The line that says where in its file a piece is from (``scf_reader.marks``)."""
    if "sheet" in place:
        return f"<!-- sheet {place['sheet']} {place['cells']} -->"
    if "speaker" in place:
        start, end = (_clock(place[at]) for at in ("start", "end"))
        return f"<!-- time {start} {end} {place['speaker']} -->"
    kind = next((kind for kind in ("page", "slide") if kind in place), None)
    return f"<!-- {kind} {place[kind]} -->" if kind else ""


def content_hash(text: str) -> str:
    """The same for texts that differ only in white space."""
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


def document_ref(source_id: uuid.UUID, path: str) -> str:
    """The ``source_ref`` of a synced document; a path too long for it is cut and hashed."""
    ref = f"knowledge:{source_id}/{path}"
    return ref if len(ref) <= 512 else f"{ref[:447]}:{hashlib.sha256(ref.encode()).hexdigest()}"


def document_date_columns(dated: DocumentDate | None) -> dict[str, Any]:
    """A document's own date as its row holds it."""
    return {
        "doc_date": dated.instant if dated else None,
        "doc_date_precision": dated.precision.value if dated else None,
        "doc_date_words": dated.words if dated else None,
    }


def latest_version(session: Session, workspace_id: uuid.UUID, source_ref: str) -> int:
    """The newest version recorded of a document; 0 for a new one."""
    newest = session.scalar(
        select(func.max(WorldDocument.version)).where(
            WorldDocument.workspace_id == workspace_id, WorldDocument.source_ref == source_ref
        )
    )
    return newest or 0


def queue_documents(
    session: Session, source_id: uuid.UUID, *, now: datetime, removal_key: RemovalKey | None = None
) -> int:
    """Queue what is new or changed in a source since its last sync was looked at; how many.

    A source that is off, or has not synced since, queues nothing. The source's row lock
    keeps two workers from queueing one sync twice.
    """
    source = session.scalar(
        select(KnowledgeSource)
        .where(KnowledgeSource.id == source_id)
        .with_for_update(skip_locked=True)
    )
    if source is None or not pages_per_day(source.config) or source.last_synced_at is None:
        return 0
    if source.kind is KnowledgeSourceKind.DOCUMENT:  # queued when it was added (#777)
        return 0
    world, synced = source.config["world"], source.last_synced_at.isoformat()
    if world.get("queued_sync") == synced:
        return 0
    source.config = {**source.config, "world": {**world, "queued_sync": synced}}

    latest: dict[str, tuple[int, str, datetime | None]] = {}
    for ref, version, known, deleted in session.execute(
        select(
            WorldDocument.source_ref,
            WorldDocument.version,
            WorldDocument.content_hash,
            WorldDocument.deleted_at,
        )
        .where(WorldDocument.knowledge_source_id == source_id)
        .order_by(WorldDocument.version)
    ):
        latest[ref] = (version, known, deleted)

    removals = Removals.of(session, source.workspace_id, removal_key)
    queued = 0
    for path, stored in _source_documents(session, source_id):
        text = removals.mask(redact_secrets(stored))
        ref, digest = document_ref(source_id, path), content_hash(text)
        version, known, deleted = latest.get(ref, (0, "", None))
        if digest == known or deleted is not None:
            continue
        session.execute(
            update(WorldDocument)
            .where(
                WorldDocument.workspace_id == source.workspace_id,
                WorldDocument.source_ref == ref,
                WorldDocument.status.in_(("pending", "waiting", "failed")),
            )
            .values(status="cancelled", error="a newer version was synced")
        )
        too_long = len(text) > MAX_DOCUMENT_CHARS
        session.add(
            WorldDocument(
                workspace_id=source.workspace_id,
                knowledge_source_id=source_id,
                source_ref=ref,
                path=path,
                version=version + 1,
                content_hash=digest,
                text=None if too_long else text,
                status="failed" if too_long else "pending",
                error=f"longer than {MAX_DOCUMENT_CHARS:,} characters" if too_long else None,
                created_at=now + timedelta(microseconds=queued),  # read in this order
            )
        )
        queued += 1
    session.flush()
    return queued


# --- claiming -------------------------------------------------------------- #


def text_shared() -> ColumnElement[bool]:
    """Whether a document's kept text may be read now (``scf_knowledge.stores.still_shared``).

    A document of an MCP connection may while one of its passages may, current or past.
    """
    from_mcp = select(KnowledgeSource.id).where(
        KnowledgeSource.id == WorldDocument.knowledge_source_id,
        KnowledgeSource.kind == KnowledgeSourceKind.MCP,
    )
    return or_(
        ~from_mcp.exists(),
        *(
            select(of.id)
            .join(KnowledgeSource, KnowledgeSource.id == of.knowledge_source_id)
            .where(
                of.knowledge_source_id == WorldDocument.knowledge_source_id,
                of.path == WorldDocument.path,
                still_shared(of),
            )
            .correlate(WorldDocument)
            .exists()
            for of in (RetrievalChunk, RetrievalChunkPast)
        ),
    )


def _due(now: datetime) -> ColumnElement[bool]:
    return or_(
        and_(
            WorldDocument.status.in_(("pending", "waiting")),
            or_(WorldDocument.next_attempt_at.is_(None), WorldDocument.next_attempt_at <= now),
        ),
        and_(WorldDocument.status == "running", WorldDocument.lease_until < now),
    )


def due_documents(
    session: Session, sources: Iterable[uuid.UUID], *, now: datetime, limit: int
) -> list[uuid.UUID]:
    """Up to ``limit`` documents of ``sources`` to read next, less those being read now."""
    running = session.scalar(
        select(func.count()).where(
            WorldDocument.status == "running", WorldDocument.lease_until >= now
        )
    )
    return list(
        session.scalars(
            select(WorldDocument.id)
            .where(WorldDocument.knowledge_source_id.in_(list(sources)), _due(now), text_shared())
            .order_by(WorldDocument.created_at, WorldDocument.id)
            .limit(max(0, limit - (running or 0)))
        )
    )


@dataclass(frozen=True)
class Claim:
    """A document one reader holds.

    ``lease_until`` tells it apart from any other's claim: attempts start again when a
    person has a document read once more.
    """

    document_id: uuid.UUID
    workspace_id: uuid.UUID
    source_ref: str
    path: str
    text: str
    pages: tuple[str, ...]
    attempt: int
    lease_until: datetime

    def held(self) -> ColumnElement[bool]:
        return and_(
            WorldDocument.id == self.document_id,
            WorldDocument.status == "running",
            WorldDocument.lease_until == self.lease_until,
        )


def _changed(session: Session, statement: Update) -> bool:
    result = session.execute(statement.execution_options(synchronize_session=False))
    return bool(cast("CursorResult[Any]", result).rowcount)


def _same_document(row: WorldDocument) -> tuple[ColumnElement[bool], ...]:
    return (
        WorldDocument.workspace_id == row.workspace_id,
        WorldDocument.source_ref == row.source_ref,
    )


def claim_document(session: Session, document_id: uuid.UUID, *, now: datetime) -> Claim | None:
    """Claim a due document and reserve its pages for today; ``None`` when it is not to be read.

    Its pages hold the paragraphs that are not in the version that was read last. Too many
    for what is left of today leave it ``waiting`` until tomorrow.
    """
    row = session.get(WorldDocument, document_id)
    source = session.get(KnowledgeSource, row.knowledge_source_id) if row else None
    if row is None or source is None or row.text is None:
        return None
    limit, lease = pages_per_day(source.config), now + LEASE
    if not limit or not _changed(
        session,
        update(WorldDocument)
        .where(WorldDocument.id == document_id, _due(now), text_shared())
        .values(
            status="running",
            attempts=WorldDocument.attempts + 1,
            lease_until=lease,
            next_attempt_at=None,
            error=None,
        ),
    ):
        return None
    session.refresh(row)
    read_before = session.scalar(
        select(WorldDocument.text)
        .where(
            *_same_document(row),
            WorldDocument.status == "done",
            WorldDocument.text.is_not(None),
        )
        .order_by(WorldDocument.version.desc())
        .limit(1)
    )
    pages = tuple(split_pages(row.source_ref, row.text, read_before=read_before or ""))
    row.pages = len(pages)
    if row.attempts > len(RETRY_AFTER) + 1:
        row.status, row.error = "failed", "the reading was interrupted every time it was tried"
    elif len(row.text) > MAX_DOCUMENT_CHARS:  # one added by hand keeps its text
        row.status, row.error = "failed", f"longer than {MAX_DOCUMENT_CHARS:,} characters"
    elif len(pages) > limit:
        row.status = "failed"
        row.error = f"it has {len(pages)} pages, more than the daily limit of {limit}"
    elif not reserve(
        session, row.workspace_id, f"source:{source.id}", len(pages), limit=limit, now=now
    ):
        row.status, row.error = "waiting", LIMIT_REACHED
        row.attempts -= 1
        row.next_attempt_at = datetime.combine(now.date() + timedelta(days=1), time(), UTC)
    if row.status != "running":
        row.lease_until = None
        session.flush()
        return None
    session.flush()
    return Claim(
        document_id,
        row.workspace_id,
        row.source_ref,
        row.title or row.path or row.source_ref,
        row.text,
        pages,
        row.attempts,
        lease,
    )


# --- switching on, and looking -------------------------------------------- #


def _configure(source: KnowledgeSource, **settings: int) -> None:
    world = (source.config or {}).get("world")
    kept = world if isinstance(world, Mapping) else {}
    source.config = {**(source.config or {}), "world": {**kept, **settings}}


def set_versions_kept(session: Session, source: KnowledgeSource, versions: int) -> None:
    """Set how many versions of a source's documents keep their text."""
    _configure(source, versions_kept=versions)
    prune_versions(session, WorldDocument.knowledge_source_id == source.id, keep=versions)


def set_pages_per_day(session: Session, source: KnowledgeSource, pages: int) -> None:
    """Set a source's daily limit; what was waiting or had failed may then be read again."""
    _configure(source, pages_per_day=pages)
    if not pages:
        return
    session.execute(
        update(WorldDocument)
        .where(
            WorldDocument.knowledge_source_id == source.id,
            WorldDocument.status.in_(("waiting", "failed", "unread")),
            WorldDocument.text.is_not(None),
        )
        .values(status="pending", attempts=0, next_attempt_at=None, error=None)
    )


def set_read_recordings(source: KnowledgeSource, on: bool) -> None:
    """Switch writing out what is said in a source's recordings on or off (#785)."""
    _configure(source, read_recordings=on)


def set_read_scans(source: KnowledgeSource, on: bool) -> None:
    """Switch reading a source's scans and pictures on or off (#785)."""
    _configure(source, read_scans=on)


def is_newest() -> ColumnElement[bool]:
    """The newest version of its document."""
    other = aliased(WorldDocument)
    newer = select(other.id).where(
        other.workspace_id == WorldDocument.workspace_id,
        other.source_ref == WorldDocument.source_ref,
        other.version > WorldDocument.version,
    )
    return ~newer.exists()


def failed_readings() -> ColumnElement[bool]:
    """The documents that are still there and whose newest version could not be read."""
    return and_(WorldDocument.status == "failed", WorldDocument.deleted_at.is_(None), is_newest())


def documents_of(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    source_id: uuid.UUID | None,
    status: str | None,
    latest: bool = False,
    failed_only: bool = False,
    kind: KnowledgeSourceKind | None = None,
    name: str | None = None,
    limit: int,
    offset: int,
) -> list[WorldDocument]:
    """The workspace's documents, newest first; with ``latest``, one version of each.

    With ``failed_only``, those whose reading failed and that are still there, oldest first.
    """
    stmt = select(WorldDocument).where(WorldDocument.workspace_id == workspace_id)
    if source_id is not None:
        stmt = stmt.where(WorldDocument.knowledge_source_id == source_id)
    if status is not None:
        stmt = stmt.where(WorldDocument.status == status)
    if kind is not None:
        of_kind = select(KnowledgeSource.id).where(
            KnowledgeSource.workspace_id == workspace_id, KnowledgeSource.kind == kind
        )
        stmt = stmt.where(WorldDocument.knowledge_source_id.in_(of_kind))
    if name:
        shown = func.coalesce(WorldDocument.title, WorldDocument.path, WorldDocument.source_ref)
        stmt = stmt.where(func.lower(shown).contains(name.lower(), autoescape=True))
    if failed_only:
        stmt = stmt.where(failed_readings()).order_by(WorldDocument.created_at, WorldDocument.id)
        return list(session.scalars(stmt.limit(limit).offset(offset)))
    if latest:
        stmt = stmt.where(is_newest())
    stmt = stmt.order_by(WorldDocument.created_at.desc(), WorldDocument.id)
    return list(session.scalars(stmt.limit(limit).offset(offset)))


def document_counts(session: Session, source_id: uuid.UUID) -> tuple[dict[str, int], Decimal]:
    """How many documents a source has in each state, and what reading them all has cost."""
    rows = session.execute(
        select(WorldDocument.status, func.count(), func.sum(WorldDocument.cost_usd))
        .where(WorldDocument.knowledge_source_id == source_id)
        .group_by(WorldDocument.status)
    ).all()
    return {status: count for status, count, _ in rows}, sum(
        (Decimal(cost or 0) for *_, cost in rows), Decimal(0)
    )


# --- while and after reading ----------------------------------------------- #


def update_claimed(session: Session, claim: Claim, **values: Any) -> bool:
    """Set ``values`` on a claimed document; ``False`` once it is no longer the claimer's."""
    return _changed(session, update(WorldDocument).where(claim.held()).values(**values))


def fail_document(session: Session, claim: Claim, reason: str, *, now: datetime) -> None:
    """End a reading that failed: to be tried again after a wait, or ``failed`` for good."""
    again = claim.attempt <= len(RETRY_AFTER)
    update_claimed(
        session,
        claim,
        status="pending" if again else "failed",
        next_attempt_at=now + RETRY_AFTER[claim.attempt - 1] if again else None,
        lease_until=None,
        error=redact_secrets(reason)[:500],
    )


def cancel_document(session: Session, document_id: uuid.UUID) -> bool:
    """Stop a reading, or keep it from starting. One that runs finds out at its next page.

    Nothing of it is stored: a reading writes its facts at the end, once it is still held.
    """
    return _changed(
        session,
        update(WorldDocument)
        .where(
            WorldDocument.id == document_id,
            WorldDocument.status.in_(("pending", "waiting", "running")),
        )
        .values(status="cancelled", error=CANCELLED, lease_until=None, next_attempt_at=None),
    )


def retry_document(session: Session, document_id: uuid.UUID) -> bool:
    """Read a document again that failed, or that an admin cancelled; its newest version only.

    One that was handed in is gone with what came with it, once its reading has failed.
    """
    return _changed(
        session,
        update(WorldDocument)
        .where(
            WorldDocument.id == document_id,
            or_(
                WorldDocument.status == "failed",
                and_(WorldDocument.status == "cancelled", WorldDocument.error == CANCELLED),
            ),
            or_(WorldDocument.knowledge_source_id.is_not(None), WorldDocument.handed.is_not(None)),
            WorldDocument.text.is_not(None),
            WorldDocument.deleted_at.is_(None),
            is_newest(),
        )
        .values(status="pending", attempts=0, next_attempt_at=None, error=None),
    )


# --- versions --------------------------------------------------------------- #


def prune_versions(session: Session, *of: ColumnElement[bool], keep: int) -> None:
    """Blank the text of the versions of the documents ``of`` past the newest ``keep``.

    The version that counts as current, the one read last, always keeps its text. The newest
    of a document that nobody reads does too, for ``keep`` is at least one. So does
    one that a live fact quotes, and one of a deleted document, for as long as it can return.
    """
    other = aliased(WorldDocument)
    same = (
        other.workspace_id == WorldDocument.workspace_id,
        other.source_ref == WorldDocument.source_ref,
    )
    newer = select(func.count()).where(*same, other.version > WorldDocument.version)
    current = select(func.max(other.version)).where(
        *same, other.status == "done", other.text.is_not(None)
    )
    quoted = (
        select(WorldEvidence.id)
        .join(WorldFact, WorldFact.id == WorldEvidence.fact_id)
        .where(WorldEvidence.document_id == WorldDocument.id, WorldFact.invalidated_at.is_(None))
    )
    session.execute(
        update(WorldDocument)
        .where(
            *of,
            WorldDocument.status.in_(("done", "failed", "cancelled")),
            WorldDocument.text.is_not(None),
            WorldDocument.deleted_at.is_(None),
            newer.scalar_subquery() >= keep,
            WorldDocument.version != func.coalesce(current.scalar_subquery(), 0),
            ~quoted.exists(),
        )
        .values(text=None)
        .execution_options(synchronize_session=False)
    )


def is_stated(session: Session, workspace_id: uuid.UUID, quotes: Iterable[str]) -> set[str]:
    """Those of ``quotes`` that a document still holds, ignoring how it is spaced.

    Only the version of a document that was read last counts, or that was added and is not
    to be read, and none of a deleted one.
    """
    looked_for = {quote: "".join(quote.split()) for quote in quotes}
    newest = (
        select(WorldDocument.source_ref, func.max(WorldDocument.version).label("version"))
        .where(
            WorldDocument.workspace_id == workspace_id,
            # An added document can have statements before it is read (#777).
            or_(
                WorldDocument.status.in_(("done", "unread")),
                and_(WorldDocument.index_state.is_not(None), WorldDocument.status != "cancelled"),
            ),
            WorldDocument.text.is_not(None),
            WorldDocument.deleted_at.is_(None),
        )
        .group_by(WorldDocument.source_ref)
        .subquery()
    )
    # shortcut: reads every document that has a quote's longest word; keep the quotes'
    # places once workspaces are too big for it.
    texts = session.scalars(
        select(WorldDocument.text)
        .join(
            newest,
            and_(
                WorldDocument.source_ref == newest.c.source_ref,
                WorldDocument.version == newest.c.version,
            ),
        )
        .where(
            WorldDocument.workspace_id == workspace_id,
            holds_any([needle(quote) for quote in looked_for], WorldDocument.text),
        )
    )
    found: set[str] = set()
    for text in texts:
        page = "".join((text or "").split())
        found |= {
            quote
            for quote, plain in looked_for.items()
            if plain in page or table_row(quote, text or "") is not None
        }
    return found


def needle(text: str) -> str | None:
    """The longest plain word of ``text``, in lower case; ``None`` when it has none."""
    return max(re.findall(r"[a-z0-9]+", text.lower()), key=len, default=None)


def holds_any(needles: Sequence[str | None], *columns: Any) -> ColumnElement[bool]:
    """Rows that hold one of ``needles``: a first cut, to be looked at word by word."""
    wanted = {word for word in needles if word is not None}
    if None in needles:
        return true()
    texts = [func.lower(cast_(column, Text)) for column in columns]
    return or_(false(), *(text.contains(word) for text in texts for word in sorted(wanted)))
