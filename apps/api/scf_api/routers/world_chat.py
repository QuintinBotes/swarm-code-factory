"""``POST /world/chat``: a question answered in words, as Server-Sent Events (#773).

Events: ``started`` (in a conversation: the id its answer is saved under), ``step`` (a tool
was used), ``sources`` (what the numbers in the next sentence stand for), ``text`` (a
sentence), then ``done`` or ``error``. The answer is made in a thread of its own: when the
client goes away the thread is told to stop, which ends the model call.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import chain
from threading import Event
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_session_factory
from scf_api.deps import DbSession, Principal, get_current_principal
from scf_api.mcp_server.registry import ToolRegistry
from scf_api.routers.mcp_server import get_mcp_tool_registry
from scf_api.routers.world import _MAX_OFFSET, AdminDep, ReaderDep, _workspace, _world_errors
from scf_api.schemas.world_chat import (
    CHAT_SETTING,
    ChatIn,
    ChatSettings,
    ConversationDetailOut,
    ConversationEditIn,
    ConversationIn,
    ConversationListOut,
    ConversationOut,
)
from scf_api.services import world_conversations
from scf_api.services.world_chat import Chat, ChatModel, Emitted, spend_cap
from scf_api.services.world_service import resolve_world_model_client
from scf_contracts import ModelClient
from scf_contracts.audit import AuditEvent
from scf_db.audit.writer import SqlAuditWriter
from scf_knowledge.redaction import redact_secrets
from scf_world.documents import reserve

router = APIRouter(prefix="/world", tags=["world"], dependencies=[Depends(get_current_principal)])

#: Seconds without an event before the connection is looked at, and kept open.
WAIT_SECONDS = 1.0


def get_chat_session_factory() -> sessionmaker[Session]:
    """The sessions an answer reads and records with (override in tests)."""
    return get_session_factory()


def get_chat_model(
    client: Annotated[ModelClient, Depends(resolve_world_model_client)],
) -> ChatModel:
    """The workspace's model, else 503 with the reason."""
    from scf_agent.providers import ModelClientConfig

    config = ModelClientConfig.from_env()
    if config is None:  # pragma: no cover - the client above was refused already
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="no model configured")
    return ChatModel(client, config.model, config.provider.value)


FactoryDep = Annotated[sessionmaker[Session], Depends(get_chat_session_factory)]
ChatModelDep = Annotated[ChatModel, Depends(get_chat_model)]
RegistryDep = Annotated[ToolRegistry, Depends(get_mcp_tool_registry)]


def _settings(session: Session, principal: Principal) -> ChatSettings:
    stored = (_workspace(session, principal).settings or {}).get(CHAT_SETTING)
    return ChatSettings.model_validate(stored or {})


def _admit(session: Session, factory: sessionmaker[Session], principal: Principal) -> None:
    """Take one question from today's, or say why not. The caller commits."""
    limit = _settings(session, principal).questions_per_day
    if limit == 0:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, detail="chat is switched off in this workspace"
        )
    if (reason := spend_cap(factory, principal.workspace_id)) is not None:
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, detail=reason)
    now = datetime.now(UTC)
    if not reserve(session, principal.workspace_id, "chat", 1, limit=limit, now=now):
        tomorrow = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), UTC)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"This workspace has asked its {limit} questions for today. "
            f"It can ask again from {tomorrow:%Y-%m-%d %H:%M} UTC.",
            headers={"Retry-After": str(int((tomorrow - now).total_seconds()) + 1)},
        )


async def events(request: Request, answer: Iterator[Emitted], stop: Event) -> AsyncIterator[str]:
    """What ``answer`` emits, as server-sent events, made in a thread of its own.

    When the client goes away, ``stop`` is set and the thread ends by itself.
    """
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[Emitted | None] = asyncio.Queue()

    def put(item: Emitted | None) -> None:
        with contextlib.suppress(RuntimeError):  # the server is shutting down
            loop.call_soon_threadsafe(queue.put_nowait, item)

    def work() -> None:
        try:
            for item in answer:
                put(item)
        finally:
            put(None)

    loop.run_in_executor(None, work)
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), WAIT_SECONDS)
            except TimeoutError:
                if await request.is_disconnected():
                    return
                yield ": keepalive\n\n"
                continue
            if item is None:
                return
            name, data = item
            yield f"event: {name}\ndata: {json.dumps(data)}\n\n"
    finally:
        stop.set()


@router.post(
    "/chat",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
    summary="Answer a question from the world model and the documents, with numbered sources.",
)
def ask(
    request: Request,
    principal: ReaderDep,
    session: DbSession,
    factory: FactoryDep,
    model: ChatModelDep,
    registry: RegistryDep,
    body: ChatIn,
) -> StreamingResponse:
    asked_at = datetime.now(UTC)  # Before the question is saved or an earlier one is read.
    _admit(session, factory, principal)
    keep, started = None, []
    if body.conversation_id is not None:
        with _world_errors():
            body, message_id = world_conversations.begin(session, principal, body)
        keep = partial(
            world_conversations.keep, workspace_id=principal.workspace_id, message_id=message_id
        )
        started = [("started", {"message_id": str(message_id)})]
    session.commit()
    stop = Event()
    chat = Chat(
        body,
        principal=principal,
        model=model,
        registry=registry,
        factory=factory,
        overrides=request.app.dependency_overrides,
        asked_at=asked_at,
        stop=stop,
        keep=keep,
    )
    return StreamingResponse(
        events(request, chain(started, chat.run()), stop),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def _require_owner(principal: ReaderDep) -> Principal:
    """A person signed in on the web: to a key, no conversation exists."""
    if not principal.web_session:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="no such conversation")
    return principal


OwnerDep = Annotated[Principal, Depends(_require_owner)]


@router.get("/conversations", response_model=ConversationListOut)
def list_conversations(
    principal: OwnerDep,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> ConversationListOut:
    """The caller's own conversations, the last used first."""
    return world_conversations.listed(session, principal, limit=limit, offset=offset)


@router.post("/conversations", response_model=ConversationOut, status_code=status.HTTP_201_CREATED)
def create_conversation(
    principal: OwnerDep, session: DbSession, body: ConversationIn
) -> ConversationOut:
    """Start a conversation, which only the caller can open."""
    out = world_conversations.create(session, principal, body.title)
    session.commit()
    return out


@router.get("/conversations/{conversation_id}", response_model=ConversationDetailOut)
def get_conversation(
    principal: OwnerDep, session: DbSession, conversation_id: uuid.UUID
) -> ConversationDetailOut:
    """One of the caller's conversations, with its messages; 404 for anyone else's."""
    with _world_errors():
        return world_conversations.detail(session, principal, conversation_id)


@router.patch("/conversations/{conversation_id}", response_model=ConversationOut)
def rename_conversation(
    principal: OwnerDep, session: DbSession, conversation_id: uuid.UUID, body: ConversationEditIn
) -> ConversationOut:
    with _world_errors():
        row = world_conversations.owned(session, principal, conversation_id)
    row.title = redact_secrets(body.title)
    session.commit()
    return ConversationOut.model_validate(row)


@router.delete("/conversations/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_conversation(
    principal: OwnerDep, session: DbSession, conversation_id: uuid.UUID
) -> None:
    """Delete a conversation and its messages. They can't be brought back."""
    with _world_errors():
        world_conversations.remove(session, principal, conversation_id)
    session.commit()


@router.get("/settings/chat", response_model=ChatSettings)
def get_chat_settings(principal: ReaderDep, session: DbSession) -> ChatSettings:
    """How many questions the workspace may ask in a day."""
    return _settings(session, principal)


@router.put("/settings/chat", response_model=ChatSettings)
def put_chat_settings(principal: AdminDep, session: DbSession, body: ChatSettings) -> ChatSettings:
    """Set the daily number of questions; 0 switches chat off (admin, audited)."""
    workspace = _workspace(session, principal)
    workspace.settings = {**(workspace.settings or {}), CHAT_SETTING: body.model_dump()}
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action="world.chat_settings_updated",
            actor_id=principal.user_id,
            target_type="workspace",
            target_id=workspace.id,
            result="success",
            details=body.model_dump(),
        )
    )
    session.commit()
    return body


__all__ = ["get_chat_model", "get_chat_session_factory", "router"]
