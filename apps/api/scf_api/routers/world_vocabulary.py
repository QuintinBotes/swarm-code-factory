"""``/world/ontology/imports``: a vocabulary from a file or a pack (#787).

Preview, import, list and take out. Only a person signed in on the web changes anything.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import ValidationError

from scf_api.deps import get_current_principal
from scf_api.routers.world import (
    PersonDep,
    ReaderDep,
    ServiceDep,
    _audit,
    _class_out,
    _entry_json,
    _relation_out,
    _world_errors,
)
from scf_api.schemas.world import (
    ClassOut,
    DifferentEntryOut,
    NewEntryOut,
    RelationOut,
    UnusedOut,
    VocabularyFileIn,
    VocabularyImportIn,
    VocabularyImportOut,
    VocabularyImportsOut,
    VocabularyPackOut,
    VocabularyPacksOut,
    VocabularyPreviewIn,
    VocabularyPreviewOut,
)
from scf_db.models import WorldVocabularyImport
from scf_reader.client import (
    READER_URL_ENV,
    FileRefusedError,
    ReaderUnavailableError,
    ask_reader,
)
from scf_world import ClassDef, NotFoundError, RelationDef, WorldValidationError
from scf_world.vocabulary_file import FileFormat, VocabularyFile
from scf_world.vocabulary_import import (
    Entry,
    apply_import,
    content_hash,
    list_imports,
    packs,
    preview_import,
    take_out,
)

__all__ = ["VOCABULARY_IMPORT_PATH", "get_vocabulary_reader", "router"]

router = APIRouter(
    prefix="/world/ontology", tags=["world"], dependencies=[Depends(get_current_principal)]
)

#: The routes whose body holds a file, so it may be larger than any other route's.
VOCABULARY_IMPORT_PATH = r"/world/ontology/imports(/preview)?"

VocabularyReader = Callable[[bytes, FileFormat], VocabularyFile]


#: Files opened at once. Each keeps one of the API's threads for as long as the reader takes.
#: shortcut: for each API process; a limit in Redis once an installation runs many.
_OPENING = threading.BoundedSemaphore(2)

#: The ending by which the file reader knows each format.
_ENDINGS: dict[FileFormat, str] = {"turtle": ".ttl", "xml": ".rdf", "json-ld": ".jsonld"}


def _ask(data: bytes, format: FileFormat) -> VocabularyFile:
    try:
        return VocabularyFile.model_validate(ask_reader(f"file{_ENDINGS[format]}", data))
    except ValidationError:  # its text would hold what the file says
        raise ReaderUnavailableError("the file reader gave no answer that can be used") from None


def get_vocabulary_reader() -> VocabularyReader | None:
    """What opens a person's file: the file reader, and never this process (§12.4)."""
    return _ask if os.environ.get(READER_URL_ENV) else None


FileReaderDep = Annotated[VocabularyReader | None, Depends(get_vocabulary_reader)]


def _read_file(file: VocabularyFileIn, reader: VocabularyReader | None) -> VocabularyFile:
    if reader is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="the file reader is not set up, so only a pack can be imported",
        )
    if not _OPENING.acquire(blocking=False):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="other vocabularies are being opened; try again in a minute",
        )
    try:
        return reader(file.content.encode(), file.format)
    except FileRefusedError as exc:
        raise WorldValidationError(str(exc)) from exc
    except ReaderUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    finally:
        _OPENING.release()


def _opened(
    body: VocabularyPreviewIn, reader: VocabularyReader | None
) -> tuple[VocabularyFile, str, str]:
    """What the pack or the file says, its hash, and its name."""
    if body.file is not None:
        file = _read_file(body.file, reader)
        return file, content_hash(body.file.content.encode()), file.name or body.file.name
    pack = packs().get(body.pack or "")
    if pack is None:
        raise NotFoundError(f"no pack {body.pack!r}")
    return pack.file, pack.content_hash, pack.file.name or pack.key


def _definition_out(definition: ClassDef | RelationDef) -> ClassOut | RelationOut:
    if isinstance(definition, ClassDef):
        return _class_out(definition)
    return _relation_out(definition)


def _import_out(row: WorldVocabularyImport, entries: int) -> VocabularyImportOut:
    return VocabularyImportOut(
        id=row.id,
        name=row.name,
        source=row.source,
        licence=row.licence,
        created_by=row.created_by,
        created_at=row.created_at,
        entries=entries,
    )


@router.get("/packs", response_model=VocabularyPacksOut)
def list_packs(principal: ReaderDep, service: ServiceDep) -> VocabularyPacksOut:
    """The vocabularies that ship with SCF. None is in use until a person imports it."""
    here = {row.content_hash for row, _ in list_imports(service, principal.workspace_id)}
    return VocabularyPacksOut(
        items=[
            VocabularyPackOut(
                key=pack.key,
                name=pack.file.name or pack.key,
                source=pack.file.source,
                licence=pack.file.licence,
                kinds=[kind.label for kind in pack.file.kinds],
                relations=[relation.label for relation in pack.file.relations],
                imported=pack.content_hash in here,
            )
            for pack in packs().values()
        ]
    )


@router.get("/imports", response_model=VocabularyImportsOut)
def list_vocabulary_imports(
    principal: ReaderDep, service: ServiceDep, reader: FileReaderDep
) -> VocabularyImportsOut:
    """What was imported, newest first."""
    rows = list_imports(service, principal.workspace_id)
    return VocabularyImportsOut(
        items=[_import_out(row, entries) for row, entries in rows], files=reader is not None
    )


@router.post("/imports/preview", response_model=VocabularyPreviewOut)
def preview_vocabulary_import(
    principal: PersonDep, service: ServiceDep, reader: FileReaderDep, body: VocabularyPreviewIn
) -> VocabularyPreviewOut:
    """What importing a pack or a file would add and where it differs. Changes nothing."""
    with _world_errors():
        file, hash_, name = _opened(body, reader)
        plan = preview_import(service, principal.workspace_id, file, hash=hash_)
    return VocabularyPreviewOut(
        name=name,
        source=file.source,
        licence=file.licence,
        version=plan.version,
        already_imported=plan.already is not None,
        new=[
            NewEntryOut(entry=entry.sort, theirs=_definition_out(theirs))
            for entry, theirs in plan.new.items()
        ],
        different=[
            DifferentEntryOut(
                entry=entry.sort, mine=_definition_out(mine), theirs=_definition_out(theirs)
            )
            for entry, (mine, theirs) in plan.different.items()
        ],
        unused=[UnusedOut(what=item.what, count=item.count) for item in plan.unused],
        imports=file.imports,
    )


@router.post("/imports", response_model=VocabularyImportOut, status_code=status.HTTP_201_CREATED)
def import_vocabulary(
    principal: PersonDep, service: ServiceDep, reader: FileReaderDep, body: VocabularyImportIn
) -> VocabularyImportOut:
    """Import a pack or a file as previewed, all of it or nothing.

    ``409`` when the vocabulary changed since the preview. The same file again only
    puts back what is missing.
    """
    with _world_errors():
        file, hash_, name = _opened(body, reader)
        result = apply_import(
            service,
            principal.workspace_id,
            file,
            hash=hash_,
            name=name,
            version=body.version,
            use_theirs={Entry(ref.entry, ref.key) for ref in body.use_theirs},
            actor_id=principal.user_id,
        )
    if result.created or result.added or result.changes:
        for change in result.changes:
            word = "class" if isinstance(change.new, ClassDef) else "relation"
            _audit(
                service,
                principal,
                f"{word}_updated",
                target_type=f"world_{word}",
                target_id=change.new.id,
                details={
                    "key": change.new.key,
                    "old": _entry_json(change.old),
                    "new": _entry_json(change.new),
                },
            )
        _audit_import(
            service,
            principal,
            "vocabulary_imported",
            result.row,
            added=result.added,
            replaced=len(result.changes),
        )
        service.session.commit()
    entries = {row.id: n for row, n in list_imports(service, principal.workspace_id)}
    return _import_out(result.row, entries[result.row.id])


@router.delete("/imports/{import_id}", status_code=status.HTTP_204_NO_CONTENT)
def take_out_vocabulary_import(
    principal: PersonDep, service: ServiceDep, import_id: uuid.UUID
) -> None:
    """Remove what an import added. ``409``, with what is in the way, when any of it is used."""
    with _world_errors():
        row, removed = take_out(service, principal.workspace_id, import_id)
    _audit_import(
        service,
        principal,
        "vocabulary_import_removed",
        row,
        removed=len(removed),
        # What a person can put back by hand.
        entries=[_entry_json(entry) for entry in removed],
    )
    service.session.commit()


def _audit_import(
    service: ServiceDep, principal: PersonDep, action: str, row: WorldVocabularyImport, **more: Any
) -> None:
    _audit(
        service,
        principal,
        action,
        target_type="world_vocabulary_import",
        target_id=row.id,
        details={"name": row.name, "content_hash": row.content_hash, **more},
    )
