"""Saved chats (#774): each belongs to one person, and to nobody else, an admin neither.

Every read goes through :func:`owned`, so that a conversation of someone else is refused
exactly as one that does not exist.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from scf_api.deps import Principal
from scf_api.schemas.world_chat import (
    MAX_HISTORY,
    MAX_TITLE,
    ChatIn,
    ChatTurn,
    ConversationDetailOut,
    ConversationListOut,
    ConversationOut,
    MessageOut,
)
from scf_api.services.world_chat import Answer
from scf_api.services.world_service import make_world_service
from scf_db.models.world import (
    REMOVED_TEXT,
    WorldConversation,
    WorldDatabase,
    WorldFact,
    WorldMessage,
    WorldRemoval,
)
from scf_knowledge.redaction import redact_secrets
from scf_world import ConflictError, NotFoundError
from scf_world.time import ensure_utc

#: An answer still "running" after this long lost its server.
LOST_AFTER = timedelta(minutes=15)


def owned(
    session: Session, principal: Principal, conversation_id: uuid.UUID | None
) -> WorldConversation:
    """The person's own conversation, else :class:`NotFoundError`; an API key has none."""
    row = (
        session.scalars(
            select(WorldConversation).where(
                WorldConversation.id == conversation_id,
                WorldConversation.workspace_id == principal.workspace_id,
                WorldConversation.user_id == principal.user_id,
            )
        ).one_or_none()
        if principal.web_session
        else None
    )
    if row is None:
        raise NotFoundError("no such conversation")
    return row


def create(session: Session, principal: Principal, title: str) -> ConversationOut:
    row = WorldConversation(
        workspace_id=principal.workspace_id,
        user_id=principal.user_id,
        title=redact_secrets(title),
        last_asked_at=datetime.now(UTC),
    )
    session.add(row)
    session.flush()
    return ConversationOut.model_validate(row)


def listed(
    session: Session, principal: Principal, *, limit: int, offset: int
) -> ConversationListOut:
    """The person's conversations, the last used first."""
    own = select(WorldConversation).where(
        WorldConversation.workspace_id == principal.workspace_id,
        WorldConversation.user_id == principal.user_id,
    )
    rows = session.scalars(
        own.order_by(WorldConversation.last_asked_at.desc(), WorldConversation.id)
        .limit(limit)
        .offset(offset)
    )
    return ConversationListOut(
        items=[ConversationOut.model_validate(row) for row in rows],
        total=session.scalar(select(func.count()).select_from(own.subquery())) or 0,
    )


def detail(
    session: Session, principal: Principal, conversation_id: uuid.UUID
) -> ConversationDetailOut:
    # shortcut: every message at once; page them once conversations run to hundreds.
    row = owned(session, principal, conversation_id)
    messages = session.scalars(
        select(WorldMessage)
        .where(WorldMessage.conversation_id == row.id)
        .order_by(WorldMessage.created_at, WorldMessage.id)
    )
    return ConversationDetailOut(
        **ConversationOut.model_validate(row).model_dump(),
        messages=[_message_out(message) for message in messages],
    )


def _message_out(row: WorldMessage) -> MessageOut:
    out = MessageOut.model_validate(row)
    if row.status == "running" and ensure_utc(row.created_at) < datetime.now(UTC) - LOST_AFTER:
        return out.model_copy(
            update={"status": "failed", "error": "The server stopped before the answer was done."}
        )
    return out


def remove(session: Session, principal: Principal, conversation_id: uuid.UUID) -> None:
    row = owned(session, principal, conversation_id)
    session.execute(delete(WorldMessage).where(WorldMessage.conversation_id == row.id))
    session.delete(row)


def begin(session: Session, principal: Principal, asked: ChatIn) -> tuple[ChatIn, uuid.UUID]:
    """Save the question; what to ask, with what was said before, and the answer's id."""
    conversation = owned(session, principal, asked.conversation_id)
    # A removal under way ends first. It has an earlier time than this answer, so :func:`keep`
    # would not see it, and the facts that are read next could still be the old ones.
    make_world_service(session).repository.lock_names(principal.workspace_id)
    now, first = datetime.now(UTC), None
    if asked.retry_of is None:
        question = WorldMessage(
            workspace_id=principal.workspace_id,
            conversation_id=conversation.id,
            role="user",
            text=redact_secrets(asked.question or ""),
            at=asked.at,
            as_of=asked.as_of,
            created_at=now,
        )
        session.add(question)
        conversation.title = conversation.title or _title(question.text)
    else:
        first, question = _retried(session, conversation.id, asked.retry_of)
        if question.text == REMOVED_TEXT:
            raise ConflictError("the question was removed, so it can't be asked again")
    conversation.last_asked_at = now
    history = _said_before(session, conversation.id, question.created_at)
    answer = WorldMessage(
        workspace_id=principal.workspace_id,
        conversation_id=conversation.id,
        role="assistant",
        status="running",
        at=asked.at,
        as_of=asked.as_of,
        set_at=asked.at,
        set_as_of=asked.as_of,
        retry_of=first.id if first is not None else None,
        created_at=now + timedelta(microseconds=1),  # after its question
    )
    session.add(answer)
    session.flush()
    return asked.model_copy(update={"question": question.text, "history": history}), answer.id


def _retried(
    session: Session, conversation_id: uuid.UUID, answer_id: uuid.UUID
) -> tuple[WorldMessage, WorldMessage]:
    """The first answer to the question that ``answer_id`` answers, and the question."""
    of = WorldMessage
    in_it = select(of).where(of.conversation_id == conversation_id)
    answer = session.scalars(in_it.where(of.id == answer_id, of.role == "assistant")).one_or_none()
    if answer is not None and answer.retry_of is not None:
        answer = session.get(WorldMessage, answer.retry_of)
    if answer is None:
        raise NotFoundError("no such answer")
    question = session.scalars(
        in_it.where(of.role == "user", of.created_at < answer.created_at)
        .order_by(of.created_at.desc())
        .limit(1)
    ).one()
    return answer, question


def _said_before(session: Session, conversation_id: uuid.UUID, before: datetime) -> list[ChatTurn]:
    """The last messages before a question, each answer as it was last given."""
    of = WorldMessage
    rows = session.scalars(
        select(of)
        .where(of.conversation_id == conversation_id, of.retry_of.is_(None), of.created_at < before)
        .order_by(of.created_at.desc())
        .limit(MAX_HISTORY)
    ).all()
    said = {row.id: row.text for row in rows}
    for row in session.scalars(
        select(of).where(of.retry_of.in_(list(said)), of.text != "").order_by(of.created_at)
    ):
        if row.retry_of is not None:
            said[row.retry_of] = row.text
    return [
        ChatTurn(role="user" if row.role == "user" else "assistant", text=said[row.id][:20_000])
        for row in reversed(rows)
        if said[row.id] not in ("", REMOVED_TEXT)
    ]


def keep(
    session: Session, answer: Answer, *, workspace_id: uuid.UUID, message_id: uuid.UUID
) -> None:
    """Save an answer that ended. Its conversation may be gone by now: then nothing is."""
    repository = make_world_service(session).repository
    # A removal for good (#759) and this go one after the other, so neither misses the other.
    repository.lock_names(workspace_id)
    sources = [source.model_dump(mode="json") for source in answer.sources]
    # What was removed while this was written may be in it in other words than a quote's.
    since = select(WorldMessage.created_at).where(WorldMessage.id == message_id).scalar_subquery()
    meanwhile = session.scalar(
        select(WorldRemoval.id)
        .where(WorldRemoval.workspace_id == workspace_id, WorldRemoval.created_at >= since)
        .limit(1)
    )
    cited = [uuid.UUID(source.id) for source in answer.sources if source.kind == "fact"]
    removed = session.scalar(
        select(func.count())
        .select_from(WorldFact)
        .where(WorldFact.id.in_(cited), WorldFact.removed_at.is_not(None))
    )
    gone = bool(meanwhile or removed) or repository.removals(workspace_id).found_in(
        (answer.text, sources)
    )
    if meanwhile:
        _blank_question(session, message_id)
    session.execute(
        update(WorldMessage)
        .where(WorldMessage.id == message_id)
        .values(
            text=REMOVED_TEXT if gone else answer.text,
            sources=[] if gone else sources,
            at=answer.at,
            as_of=answer.as_of,
            status=answer.status,
            error=answer.error,
            cost_usd=answer.cost_usd,
        )
    )


def _blank_question(session: Session, answer_id: uuid.UUID) -> None:
    """Take away the question too, and the title made of it, where a database could be asked.

    The removal looked before the chat was known to read a database, and so kept the person's
    words. The question that the database got is blanked in the same case.
    """
    answer = session.get(WorldMessage, answer_id)
    if answer is None or not session.scalar(
        select(WorldDatabase.id).where(WorldDatabase.workspace_id == answer.workspace_id).limit(1)
    ):
        return
    _, question = _retried(session, answer.conversation_id, answer_id)
    conversation = session.get_one(WorldConversation, answer.conversation_id)
    if conversation.title == _title(question.text):
        conversation.title = REMOVED_TEXT
    question.text = REMOVED_TEXT


def _title(question: str) -> str:
    return " ".join(question.split())[:MAX_TITLE]


__all__ = ["begin", "create", "detail", "keep", "listed", "owned", "remove"]
