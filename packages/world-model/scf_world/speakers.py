"""Who speaks in a recording (#785).

A speaker is "Speaker 1" until a person says who it is, and the name counts for that recording
only: nothing of a voice is kept, so nobody is recognised in another one.
"""

from __future__ import annotations

import re
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_contracts.redaction import redact_secrets
from scf_db.models.world import WorldDocument, WorldSpeaker
from scf_world.ledger import WorldValidationError
from scf_world.service import WorldModelService

__all__ = ["name_speaker", "speakers_of"]

_SPEAKER = re.compile(r"^<!-- time \S+ \S+ (Speaker \d+) -->$", re.MULTILINE)


def speakers_of(session: Session, document: WorldDocument) -> dict[str, str | None]:
    """The speakers of a recording in the order they speak, each with its name if it has one."""
    labels = dict.fromkeys(_SPEAKER.findall(document.text or ""))
    if not labels:
        return {}
    named = session.execute(
        select(WorldSpeaker.label, WorldSpeaker.name).where(WorldSpeaker.document_id == document.id)
    )
    return labels | {label: name for label, name in named if label in labels}


def name_speaker(
    world: WorldModelService, document: WorldDocument, label: str, name: str | None, *, actor: str
) -> bool:
    """Say who ``label`` is, or with ``None`` that it isn't known; ``False`` for no such speaker."""
    session = world.session
    world.repository.lock_names(document.workspace_id)
    if label not in speakers_of(session, document):
        return False
    row = session.scalar(
        select(WorldSpeaker).where(
            WorldSpeaker.document_id == document.id, WorldSpeaker.label == label
        )
    )
    if name is None:
        if row is not None:
            session.delete(row)
        session.flush()
        return True
    name = " ".join(name.split())
    if not name:
        raise WorldValidationError("a name is needed")
    if world.repository.removals(document.workspace_id).mask(redact_secrets(name)) != name:
        raise WorldValidationError("this name was removed for good, or holds a secret")
    if row is None:
        row = WorldSpeaker(
            id=uuid.uuid4(),
            workspace_id=document.workspace_id,
            document_id=document.id,
            label=label,
        )
        session.add(row)
    row.name, row.named_by = name, actor
    session.flush()
    return True
