"""Uploaded files that wait until the file reader has read them (#784).

The file itself is kept only until then. What is left of it is its text, as a document
like any other that was added by hand (:mod:`scf_world.added`).
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta

from sqlalchemy import case, delete, exists, func, or_, select, update
from sqlalchemy.orm import Session

from scf_contracts.redaction import redact_secrets
from scf_db.models import KnowledgeSource, KnowledgeUpload
from scf_db.models.world import WorldDocument
from scf_knowledge.sync import MAX_LOST, READER_STOPPED
from scf_reader.kinds import is_recording
from scf_world.added import SOUND, _source, _store, _title, replace_older, storable
from scf_world.documents import MAX_DOCUMENT_CHARS, _changed, pages_per_day
from scf_world.ledger import ConflictError, WorldValidationError
from scf_world.service import WorldModelService
from scf_world.versions import versions_of

PART_BYTES = 1_000_000
#: How long a file is kept when it can't be read.
KEPT_FOR = timedelta(days=7)
#: Longer than one file takes to read, its wait for a turn included.
LEASE = timedelta(minutes=25)
#: The most files of one workspace that may wait at once.
MAX_WAITING = 100
#: Of those, recordings: each may have 100 MB.
MAX_RECORDINGS_WAITING = 10

EXPIRED = f"it could not be read in {KEPT_FOR.days} days and is no longer kept: add it again"


def add_upload(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    *,
    name: str,
    data: bytes,
    added_by: str,
    client_ref: str | None = None,
) -> tuple[WorldDocument, bool]:
    """Keep the file ``data`` called ``name`` to be read; the document, and whether it is new.

    As :func:`scf_world.added.add_document`, by the file's bytes instead of its text.
    """
    if not all(map(storable, (name, client_ref or ""))):
        raise WorldValidationError("this is not a name")
    session = world.session
    world.repository.lock_names(workspace_id)
    source = _source(session, workspace_id)
    waiting = (
        select(func.count())
        .select_from(WorldDocument)
        .where(
            WorldDocument.workspace_id == workspace_id,
            WorldDocument.index_state == "pending",
            WorldDocument.text.is_(None),
            WorldDocument.deleted_at.is_(None),
        )
    )
    if (session.scalar(waiting) or 0) >= MAX_WAITING:
        raise ConflictError(f"{MAX_WAITING} files are waiting to be read: try again later")
    sounds = waiting.where(
        exists().where(
            KnowledgeUpload.document_id == WorldDocument.id, KnowledgeUpload.suffix.in_(SOUND)
        )
    )
    if is_recording(name) and (session.scalar(sounds) or 0) >= MAX_RECORDINGS_WAITING:
        raise ConflictError(
            f"{MAX_RECORDINGS_WAITING} recordings are waiting to be read: try again later"
        )
    digest = hashlib.sha256(data).hexdigest()
    removals = world.repository.removals(workspace_id)
    row, created = _store(
        world,
        source,
        known_as=f"ref:{client_ref}" if client_ref else f"file:{digest}",
        title=_title(removals.mask(redact_secrets(name)), ""),
        digest=digest,
        text=None,
        added_by=added_by,
    )
    if created or row.index_state == "failed":
        row.index_state, row.index_error, row.lease_until = "pending", None, None
        row.attempts = 0
        session.execute(delete(KnowledgeUpload).where(KnowledgeUpload.document_id == row.id))
        session.add_all(
            KnowledgeUpload(
                workspace_id=workspace_id,
                document_id=row.id,
                part=part,
                suffix=name.rpartition(".")[2].lower()[:16],
                data=data[at : at + PART_BYTES],
                created_at=world._now(),
            )
            for part, at in enumerate(range(0, len(data), PART_BYTES))
        )
        session.flush()
    return row, created


def take_upload(
    session: Session, document_id: uuid.UUID, *, now: datetime
) -> tuple[str, bytes] | None:
    """Claim a waiting file: a name with its ending, and its bytes. ``None`` if it is not to
    be read, or if another worker is reading it."""
    claim = (
        update(WorldDocument)
        .where(
            WorldDocument.id == document_id,
            WorldDocument.index_state == "pending",
            WorldDocument.text.is_(None),
            WorldDocument.deleted_at.is_(None),
            or_(WorldDocument.lease_until.is_(None), WorldDocument.lease_until < now),
        )
        .values(lease_until=now + LEASE, index_error=None)
    )
    if not _changed(session, claim):
        return None
    parts = session.execute(
        select(KnowledgeUpload.suffix, KnowledgeUpload.data)
        .where(KnowledgeUpload.document_id == document_id)
        .order_by(KnowledgeUpload.part)
    ).all()
    if not parts:
        return None
    return f"file.{parts[0].suffix}", b"".join(part.data for part in parts)


def renew_lease(session: Session, document_id: uuid.UUID, *, now: datetime) -> None:
    """Keep a file that is still being read from being taken by another worker."""
    _set(session, document_id, lease_until=now + LEASE)


def recording_is_read(session: Session, *, now: datetime) -> bool:
    """Whether a worker is reading a recording now, of any workspace."""
    of = select(KnowledgeUpload.document_id).where(KnowledgeUpload.suffix.in_(SOUND))
    leased = exists().where(
        WorldDocument.id.in_(of),
        WorldDocument.index_state == "pending",
        WorldDocument.index_error.is_(None),
        WorldDocument.lease_until > now,
    )
    return bool(session.scalar(select(leased)))


def keep_text(world: WorldModelService, document_id: uuid.UUID, text: str) -> None:
    """Store what was read from an uploaded file, and let the file go."""
    session = world.session
    workspace_id = session.scalar(
        select(WorldDocument.workspace_id).where(WorldDocument.id == document_id)
    )
    if workspace_id is None:
        return
    world.repository.lock_names(workspace_id)
    row = session.get_one(WorldDocument, document_id, populate_existing=True, with_for_update=True)
    row.lease_until = None
    if row.text is not None or row.index_state != "pending" or row.deleted_at is not None:
        return
    text = world.repository.removals(workspace_id).mask(redact_secrets(text)).strip()
    if not text:
        refuse_upload(session, document_id, "there is no text in it")
        return
    session.execute(delete(KnowledgeUpload).where(KnowledgeUpload.document_id == document_id))
    row.text, row.attempts = text, 0
    source = session.get(KnowledgeSource, row.knowledge_source_id)
    if versions_of(session, row)[0].id != row.id:
        row.status, row.error = "cancelled", "a newer version was added"
        session.flush()
        return
    if not pages_per_day(source.config if source else None):
        row.status = "unread"
    elif len(text) > MAX_DOCUMENT_CHARS:
        row.status, row.error = "failed", f"longer than {MAX_DOCUMENT_CHARS:,} characters"
    else:
        row.status = "pending"
    session.flush()
    replace_older(world, row)


def wait_with_upload(
    session: Session, document_id: uuid.UUID, reason: str, *, until: datetime | None = None
) -> None:
    """Leave a file to be tried again soon, or after ``until``, saying why it still waits."""
    _set(session, document_id, index_error=reason, lease_until=until)


def lost_with_upload(session: Session, document_id: uuid.UUID, reason: str) -> None:
    """Note that the reader was lost on a file, which now waits behind the others (#784).

    Until it has a text, the document's ``attempts`` count these.
    """
    lost = WorldDocument.attempts + 1
    session.execute(
        update(WorldDocument)
        .where(WorldDocument.id == document_id, WorldDocument.text.is_(None))
        .values(
            attempts=lost,
            index_state=case((lost >= MAX_LOST, "failed"), else_=WorldDocument.index_state),
            index_error=case((lost >= MAX_LOST, READER_STOPPED), else_=reason),
            lease_until=None,
        )
        .execution_options(synchronize_session=False)
    )


def refuse_upload(session: Session, document_id: uuid.UUID, reason: str) -> None:
    """Say why a file can't be read. A person may ask to try again."""
    _set(session, document_id, index_state="failed", index_error=reason, lease_until=None)


def _set(session: Session, document_id: uuid.UUID, **values: object) -> None:
    of = (WorldDocument.id == document_id, WorldDocument.text.is_(None))
    session.execute(update(WorldDocument).where(*of).values(**values))


def retry_upload(world: WorldModelService, document: WorldDocument) -> None:
    """Have a file that could not be read read again, if it is still here."""
    kept = exists().where(KnowledgeUpload.document_id == document.id)
    again = (
        update(WorldDocument)
        .where(WorldDocument.id == document.id, WorldDocument.index_state == "failed", kept)
        .values(index_state="pending", index_error=None, lease_until=None, attempts=0)
    )
    if not _changed(world.session, again):
        raise ConflictError("there is no file here to read again: add it again")
    world.session.refresh(document)


def forget_uploads(session: Session, *, now: datetime) -> None:
    """Let go of the files that were kept long enough."""
    old = select(KnowledgeUpload.document_id).where(KnowledgeUpload.created_at < now - KEPT_FOR)
    session.execute(
        update(WorldDocument)
        .where(
            WorldDocument.id.in_(old),
            WorldDocument.index_state == "pending",
            WorldDocument.text.is_(None),
        )
        .values(index_state="failed", index_error=EXPIRED, lease_until=None)
        .execution_options(synchronize_session=False)
    )
    session.execute(delete(KnowledgeUpload).where(KnowledgeUpload.created_at < now - KEPT_FOR))


__all__ = [
    "add_upload",
    "forget_uploads",
    "keep_text",
    "lost_with_upload",
    "recording_is_read",
    "refuse_upload",
    "renew_lease",
    "retry_upload",
    "take_upload",
    "wait_with_upload",
]
