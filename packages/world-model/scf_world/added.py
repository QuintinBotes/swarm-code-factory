"""Documents that a person or a program adds, and statements about them (#777).

They belong to one knowledge source of the workspace, made when it is first needed. Every
function works in the caller's transaction and leaves the commit to it.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy import case, exists, select, update
from sqlalchemy.orm import Session

from scf_contracts.redaction import redact_secrets
from scf_db.models import KnowledgeSource, KnowledgeUpload, Workspace
from scf_db.models.enums import KnowledgeSourceKind
from scf_db.models.world import WorldDocument
from scf_reader.kinds import KINDS
from scf_world.documents import (
    content_hash,
    document_ref,
    pages_per_day,
    prune_versions,
    versions_kept,
)
from scf_world.extraction import DropReason, RawStatement, VerifiedStatement, verify
from scf_world.ledger import ConflictError, InvalidatedReason, WorldValidationError
from scf_world.reading import Reading
from scf_world.service import WorldModelService
from scf_world.versions import index_document, versions_of

#: The ``uri`` and the name of the source they belong to.
ADDED_URI = "scf:added"
ADDED_NAME = "Added by hand"
#: The endings of recordings, as an upload has them.
SOUND = [end[1:] for end, kind in KINDS.items() if kind.recording]
#: The most statements one call may send.
MAX_STATEMENTS = 500

#: Why a statement was refused, in words.
_REFUSED = {
    DropReason.QUOTE_NOT_IN_CHUNK: "the quote is not in the document, word for word",
    DropReason.NAME_NOT_IN_TEXT: "the document doesn't name what the statement is about",
    DropReason.TIME_NOT_IN_QUOTE: "the date is not in the quote",
    DropReason.MALFORMED_ITEM: "its start is not before its end",
}


def storable(text: str) -> bool:
    """Whether Postgres can keep ``text``: no NUL, and no half of a surrogate pair."""
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return "\0" not in text


def _source(session: Session, workspace_id: uuid.UUID) -> KnowledgeSource:
    """The workspace's source for added documents, locked: they are added one at a time."""
    session.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    of = (KnowledgeSource.workspace_id == workspace_id, KnowledgeSource.uri == ADDED_URI)
    source = session.scalar(select(KnowledgeSource).where(*of).with_for_update())
    if source is None:
        source = KnowledgeSource(
            workspace_id=workspace_id,
            kind=KnowledgeSourceKind.DOCUMENT,
            name=ADDED_NAME,
            uri=ADDED_URI,
            config={},
        )
        session.add(source)
        session.flush()
    return source


def added_config(session: Session, workspace_id: uuid.UUID) -> dict[str, Any]:
    """The settings of the source for added documents; empty where nothing was added yet."""
    of = (KnowledgeSource.workspace_id == workspace_id, KnowledgeSource.uri == ADDED_URI)
    return session.scalar(select(KnowledgeSource.config).where(*of)) or {}


def _title(given: str | None, text: str) -> str:
    first = next((line.strip("# \t") for line in text.splitlines() if line.strip("# \t")), "")
    return " ".join((given or first).split())[:255] or "Untitled"


def add_document(
    world: WorldModelService,
    workspace_id: uuid.UUID,
    *,
    text: str,
    added_by: str,
    title: str | None = None,
    client_ref: str | None = None,
) -> tuple[WorldDocument, bool]:
    """Add ``text``, or find it: the document, and whether anything new was stored.

    ``client_ref`` is what the caller calls it: other text under the same one is a new
    version. Without one, the text itself says whether it is here already.
    """
    if not all(map(storable, (text, title or "", client_ref or ""))):
        raise WorldValidationError("this is not text")
    session = world.session
    # First, as everything that changes documents and facts does: no deadlock.
    world.repository.lock_names(workspace_id)
    source = _source(session, workspace_id)
    removals = world.repository.removals(workspace_id)
    text = removals.mask(redact_secrets(text)).strip()
    if not text:
        raise WorldValidationError("there is no text in it")
    title = _title(removals.mask(redact_secrets(title or "")), text)
    digest = content_hash(text)
    row, created = _store(
        world,
        source,
        known_as=f"ref:{client_ref}" if client_ref else f"text:{digest}",
        title=title,
        digest=digest,
        text=text,
        added_by=added_by,
    )
    if created:
        replace_older(world, row)
    return row, created


def _store(
    world: WorldModelService,
    source: KnowledgeSource,
    *,
    known_as: str,
    title: str,
    digest: str,
    text: str | None,
    added_by: str,
) -> tuple[WorldDocument, bool]:
    """The newest version of what is ``known_as`` this: with this ``digest``, or a new one."""
    session = world.session
    # No name a caller chose is part of the path: some file names mean something to SCF.
    path = f"added/{hashlib.sha256(known_as.encode()).hexdigest()[:32]}.md"
    row = WorldDocument(
        workspace_id=source.workspace_id,
        knowledge_source_id=source.id,
        source_ref=document_ref(source.id, path),
        path=path,
        title=title,
        added_by=added_by,
        content_hash=digest,
        text=text,
        version=1,
        index_state="pending",
        # Without its text, which is still to come, there is nothing to read.
        status="pending" if text is not None and pages_per_day(source.config) else "unread",
    )
    newest = next(iter(versions_of(session, row, locked=True)), None)
    if newest is not None:
        if newest.deleted_at is not None:
            raise ConflictError(
                "this document was deleted: bring it back, or send it under another name"
            )
        if newest.content_hash == digest:
            return newest, False
        row.version = newest.version + 1
    row.created_at = row.updated_at = world._now()
    session.add(row)
    session.flush()
    return row, True


def replace_older(world: WorldModelService, row: WorldDocument) -> None:
    """Let ``row``, whose text is here now, take the place of the versions before it."""
    session = world.session
    of = (
        WorldDocument.workspace_id == row.workspace_id,
        WorldDocument.source_ref == row.source_ref,
    )
    session.execute(
        update(WorldDocument)
        .where(
            *of,
            WorldDocument.version < row.version,
            WorldDocument.status.in_(("pending", "waiting", "failed", "unread")),
        )
        .values(status="cancelled", error="a newer version was added")
    )
    if row.version > 1 and row.status == "unread":
        # Nothing is going to read it, and what it no longer says needs no model to see.
        world.withdraw_read_from(
            row.workspace_id, row.source_ref, reason=InvalidatedReason.UNSTATED
        )
        source = session.get(KnowledgeSource, row.knowledge_source_id)
        prune_versions(session, *of, keep=versions_kept(source.config if source else None))


def pending_added(session: Session, *, recordings: bool = False) -> list[uuid.UUID]:
    """The added documents whose text is not in search yet, oldest first; files that are
    still to be read (:mod:`scf_world.uploads`) come last, as they take longest, and of those
    the ones that the reader was lost on.

    Those of ``recordings`` apart: each can take hours.
    """
    sound = exists().where(
        KnowledgeUpload.document_id == WorldDocument.id, KnowledgeUpload.suffix.in_(SOUND)
    )
    return list(
        session.scalars(
            select(WorldDocument.id)
            .where(WorldDocument.index_state == "pending", WorldDocument.deleted_at.is_(None))
            .where(sound if recordings else ~sound)
            .order_by(
                WorldDocument.text.is_(None),
                case((WorldDocument.text.is_(None), WorldDocument.attempts), else_=0),
                WorldDocument.created_at,
            )
        )
    )


def index_added(world: WorldModelService, document_id: uuid.UUID) -> uuid.UUID | None:
    """Put an added document's text in search; its source, or ``None`` if there is no need."""
    session = world.session
    workspace_id = session.scalar(
        select(WorldDocument.workspace_id).where(WorldDocument.id == document_id)
    )
    if workspace_id is None:
        return None
    # A removal for good and this go one after the other, or it would miss the new passages.
    world.repository.lock_names(workspace_id)
    row = session.scalar(
        select(WorldDocument)
        .where(
            WorldDocument.id == document_id,
            WorldDocument.index_state == "pending",
            WorldDocument.deleted_at.is_(None),
        )
        .with_for_update(skip_locked=True)
    )
    if row is None:
        return None
    if versions_of(session, row)[0].id == row.id:
        if row.text is None:  # a file that is still to be read
            return None
        index_document(world, row, row.text)
    row.index_state, row.index_error = "done", None
    session.flush()
    return row.knowledge_source_id


@dataclass(frozen=True)
class StatementOutcome:
    """What became of one statement: ``recorded``, ``known`` or ``refused``."""

    status: str
    fact_id: uuid.UUID | None = None
    reason: str | None = None


def add_statements(
    world: WorldModelService, document: WorldDocument, items: Sequence[object], *, actor: str
) -> list[StatementOutcome]:
    """Record statements about a document, each checked as if read from it; one outcome each."""
    world.repository.lock_names(document.workspace_id)
    newest = versions_of(world.session, document)[0]
    if newest.deleted_at is not None:
        raise ConflictError("this document is deleted")
    if newest.id != document.id or document.text is None:
        raise ConflictError("there is a newer version of this document")
    outcomes: list[StatementOutcome | None] = []
    accepted: list[VerifiedStatement] = []
    for item in items:
        found = _checked(document.text, item)
        if isinstance(found, str):
            outcomes.append(StatementOutcome("refused", reason=found))
        else:
            outcomes.append(None)
            accepted.append(found)
    result = world._store_reading(
        document.workspace_id,
        Reading(1, tuple((0, statement) for statement in accepted), ()),
        source_ref=document.source_ref,
        actor=actor,
        document_id=document.id,
        suggest_unsure=False,
    )
    stored = iter(result.stored)
    out: list[StatementOutcome] = []
    for outcome in outcomes:
        if outcome is None:
            fact_id, created = next(stored)
            outcome = (
                StatementOutcome("refused", reason="it was removed for good")
                if fact_id is None
                else StatementOutcome("recorded" if created else "known", fact_id)
            )
        out.append(outcome)
    return out


def _checked(text: str, item: object) -> VerifiedStatement | str:
    """The statement, or why it is refused."""
    if not isinstance(item, dict) or not storable(json.dumps(item, ensure_ascii=False)):
        return "it is not a statement"
    if "\\u0000" in json.dumps(item):
        return "it is not a statement"
    try:
        raw = RawStatement.model_validate(item)
    except ValidationError as exc:
        error: Any = exc.errors()[0]
        where = ".".join(map(str, error["loc"]))
        return f"{where}: {error['msg']}" if where else str(error["msg"])
    accepted, drops = verify(text, text[:1500], [raw])
    return accepted[0] if accepted else _REFUSED.get(drops[0].reason, drops[0].reason.value)


__all__ = [
    "ADDED_NAME",
    "ADDED_URI",
    "MAX_STATEMENTS",
    "StatementOutcome",
    "add_document",
    "add_statements",
    "added_config",
    "index_added",
    "pending_added",
    "replace_older",
    "storable",
]
