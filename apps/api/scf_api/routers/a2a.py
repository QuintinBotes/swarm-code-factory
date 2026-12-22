"""SCF's A2A interface (#211): the public Agent Card, and ``POST /a2a`` (JSON-RPC).

An A2A task is a governed workflow run. ``SendMessage`` creates a board task for the
message and starts its run through the same service ``POST /agent/runs`` uses;
``CancelTask`` is the workflow's cancel transition. The message's text is untrusted
(ADR-0014): the agent reads it as data under its source's label, and it can set no
server-owned setting.

Order of checks, as ``POST /mcp``: authentication (401) → body size (413) → JSON-RPC
parsing → protocol version → the operation's permission → its parameters. Every
``SendMessage`` writes one audit event with a SHA-256 of the message, never its text.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from scf_api.a2a.card import A2A_VERSION, CARD_PATH, INTERFACE_PATH, build_agent_card
from scf_api.a2a.errors import a2a_error, invalid, refused
from scf_api.a2a.signing import JWKS_PATH, jwk_set, sign_card
from scf_api.a2a.tasks import (
    CONTEXT_ID_PATH,
    TERMINAL,
    ListParams,
    SendParams,
    TaskParams,
    parse,
    read_parts,
    statuses_of,
    to_task,
)
from scf_api.auth.rbac import Permission, can
from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.mcp_server.protocol import (
    INTERNAL_ERROR,
    METHOD_NOT_FOUND,
    JsonRpcError,
    failure,
    parse_message,
    success,
)
from scf_api.observability.audit import AuditCategory, AuditLog, compute_payload_hash
from scf_api.realtime.broadcaster import Broadcaster, emit_event, get_broadcaster
from scf_api.routers.board import BoardServiceDep
from scf_api.routers.mcp_server import MAX_BODY_BYTES
from scf_api.routers.workflow import (
    TransitionRequest,
    get_red_team_fn,
    get_workflow_engine,
    transition,
)
from scf_api.services.agent_dispatch import (
    MAX_TRACKER_BODY_CHARS,
    DurableEngineUnavailable,
    GovernedRunRefused,
    SpendCapRefused,
    parse_acceptance_criteria,
    repo_connected,
    start_governed_run,
)
from scf_api.services.approval_service import get_approval_service
from scf_api.services.attestation_keys import existing_signing_key
from scf_api.services.factory_pause import FactoryPaused
from scf_api.services.workflow_engine import resolve_backend
from scf_api.services.workflow_gate_hook import EVENT_CANCEL
from scf_api.services.workflow_runs import cursor_after, list_runs_by_update, parse_cursor
from scf_api.settings import Settings, get_settings
from scf_approval import ApprovalService
from scf_auth.errors import KeyMaterialError
from scf_board.exceptions import NoProjectError
from scf_contracts import AgentObjective, RepoTarget, TaskDTO
from scf_contracts.realtime import RealtimeEvent, RealtimeEventType
from scf_db.models import RepositoryConnection, WorkflowRun
from scf_obs.attest.signing import SigningKey
from scf_workflow.red_team_gate import RedTeamFn

#: The label the agent's prompt puts on the message's text (ADR-0014).
SOURCE = "a2a"
_TITLE_CHARS = 200

logger = logging.getLogger(__name__)

#: Mounted at the application root, without credentials.
card_router = APIRouter(tags=["a2a"])
router = APIRouter(tags=["a2a"])


def get_a2a_audit_log() -> AuditLog:
    from scf_api.observability.audit_db import default_audit_log

    return default_audit_log()


@dataclass(frozen=True)
class _Call:
    """What an operation needs: the caller, and the services of the REST routes."""

    principal: Annotated[Principal, Depends(get_current_principal)]
    session: Annotated[Session, Depends(get_db)]
    board: BoardServiceDep
    engine: Annotated[Any, Depends(get_workflow_engine)]
    red_team_fn: Annotated[RedTeamFn | None, Depends(get_red_team_fn)]
    approvals: Annotated[ApprovalService, Depends(get_approval_service)]
    broadcaster: Annotated[Broadcaster, Depends(get_broadcaster)]
    audit: Annotated[AuditLog, Depends(get_a2a_audit_log)]

    def require(self, permission: Permission) -> None:
        if not can(self.principal.role, permission):
            raise refused(
                "PERMISSION_DENIED",
                f"the caller lacks the {permission.value} permission",
                http_status=status.HTTP_403_FORBIDDEN,
            )

    def run(self, task_id: str) -> WorkflowRun:
        """The caller's own run; another workspace's reads as not found."""
        try:
            run_id = uuid.UUID(task_id)
        except ValueError:
            run_id = None
        found = run_id and self.session.scalar(
            select(WorkflowRun).where(
                WorkflowRun.id == run_id,
                WorkflowRun.workspace_id == self.principal.workspace_id,
            )
        )
        if not found:
            raise a2a_error("TASK_NOT_FOUND", "task not found")
        return found


def _repository(call: _Call, named: str | None) -> str:
    """The repository the message names, or the workspace's only one."""
    workspace_id = call.principal.workspace_id
    if named is not None:
        if "\x00" in named or not repo_connected(call.session, workspace_id, named):
            raise invalid("message.parts", "the repository is not connected to this workspace")
        return named
    connected = call.session.scalars(
        select(RepositoryConnection.name)
        .where(
            RepositoryConnection.workspace_id == workspace_id,
            RepositoryConnection.is_active.is_(True),
        )
        .distinct()
        .limit(2)
    ).all()
    if len(connected) != 1:
        raise invalid(
            "message.parts",
            'name the repository in a data part, {"repository": "owner/name"}: '
            "the workspace does not have exactly one",
        )
    return connected[0]


def _start(call: _Call, params: dict[str, Any]) -> WorkflowRun:
    call.require(Permission.RUN_AGENT)
    sent = parse(SendParams, params)
    message, configuration = sent.message, sent.configuration
    if configuration.task_push_notification_config is not None:
        raise a2a_error("PUSH_NOTIFICATION_NOT_SUPPORTED", "SCF sends no push notifications")
    if message.task_id:
        run = call.run(message.task_id)
        if message.context_id and message.context_id != to_task(run)["contextId"]:
            raise invalid("message.contextId", "is not the context of message.taskId")
        raise a2a_error("UNSUPPORTED_OPERATION", "SCF does not continue a task with a message")
    text, named = read_parts(message.parts, max_chars=MAX_TRACKER_BODY_CHARS)
    if not configuration.return_immediately:
        raise a2a_error(
            "UNSUPPORTED_OPERATION",
            "SCF does not hold a request until a run ends: send "
            "configuration.returnImmediately: true and poll GetTask",
        )
    if resolve_backend() != "temporal":
        raise a2a_error("UNSUPPORTED_OPERATION", "governed runs need the durable engine")
    repo = _repository(call, named)
    title = text.splitlines()[0][:_TITLE_CHARS]
    try:
        task = call.board.create_task(
            TaskDTO(
                title=title, description=text, acceptance_criteria=parse_acceptance_criteria(text)
            )
        )
    except NoProjectError:
        raise refused("NO_PROJECT", "the workspace has no project for the board task") from None
    assert task.id is not None  # the board assigns it
    try:
        run_id, _ = start_governed_run(
            call.session,
            workspace_id=call.principal.workspace_id,
            objective=AgentObjective(
                task_id=task.id,
                objective=title,
                description=text,
                repo_targets=[RepoTarget(repo=repo)],
            ),
            started_by=f"user:{call.principal.user_id}",
            server_context={
                "source": SOURCE,
                "a2a": {"message_id": message.message_id, "context_id": message.context_id or None},
            },
        )
    except Exception as exc:
        _drop_unused_task(call, task.id)
        if isinstance(exc, GovernedRunRefused | SpendCapRefused):
            raise refused("RUN_REFUSED", exc.reason) from exc
        if isinstance(exc, FactoryPaused):
            raise refused("RUN_REFUSED", str(exc)) from exc
        if isinstance(exc, DurableEngineUnavailable):
            raise refused("ENGINE_UNAVAILABLE", "the durable engine could not start it") from exc
        raise
    event = RealtimeEvent(
        type=RealtimeEventType.TASK_CREATED,
        workspace_id=call.principal.workspace_id,
        task_id=task.id,
        payload={"status": task.status.value},
    )
    anyio.from_thread.run(emit_event, call.broadcaster, event)
    return call.run(str(run_id))


def _drop_unused_task(call: _Call, task_id: uuid.UUID) -> None:
    """A message that started no run leaves no task; one whose run failed to start keeps both."""
    call.session.rollback()
    if not call.session.scalar(select(WorkflowRun.id).where(WorkflowRun.task_id == task_id)):
        call.board.delete_task(task_id)


def send_message(call: _Call, params: dict[str, Any]) -> dict[str, Any]:
    outcome, target = "error", None
    try:
        run = _start(call, params)
        outcome, target = "ok", str(run.id)
        return {"task": to_task(run)}
    except JsonRpcError:
        outcome = "refused"
        raise
    finally:
        call.audit.record(
            category=AuditCategory.AGENT_ACTION,
            action="a2a.message_sent",
            actor=str(call.principal.user_id),
            workspace_id=call.principal.workspace_id,
            target=target,
            status=outcome,
            payload_hash=compute_payload_hash(params.get("message")),
        )


def get_task(call: _Call, params: dict[str, Any]) -> dict[str, Any]:
    call.require(Permission.READ)
    return to_task(call.run(parse(TaskParams, params).id))


def list_tasks(call: _Call, params: dict[str, Any]) -> dict[str, Any]:
    call.require(Permission.READ)
    asked = parse(ListParams, params)
    try:
        after = parse_cursor(asked.page_token) if asked.page_token else None
    except ValueError:
        raise invalid("pageToken", "is not a page token of this server") from None
    state = asked.status if asked.status != "TASK_STATE_UNSPECIFIED" else None
    runs, total, more = list_runs_by_update(
        call.session,
        workspace_id=call.principal.workspace_id,
        statuses=statuses_of(state) if state else None,
        context_path=CONTEXT_ID_PATH,
        context_id=asked.context_id or None,
        updated_since=asked.status_timestamp_after,
        limit=asked.page_size,
        after=after,
    )
    return {
        "tasks": [to_task(run) for run in runs],
        "nextPageToken": cursor_after(runs[-1]) if more else "",
        "pageSize": asked.page_size,
        "totalSize": total,
    }


def cancel_task(call: _Call, params: dict[str, Any]) -> dict[str, Any]:
    """The route's cancel transition, under its permission and rules (spec K §4.2)."""
    call.require(Permission.WRITE)
    run = call.run(parse(TaskParams, params).id)
    if run.status in TERMINAL:
        raise a2a_error("TASK_NOT_CANCELABLE", "the task has ended")
    try:
        transition(
            engine=call.engine,
            session=call.session,
            principal=call.principal,
            red_team_fn=call.red_team_fn,
            approvals=call.approvals,
            broadcaster=call.broadcaster,
            run_id=run.id,
            request=TransitionRequest(event=EVENT_CANCEL),
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            raise refused("PERMISSION_DENIED", str(exc.detail), http_status=403) from exc
        raise a2a_error("TASK_NOT_CANCELABLE", "the run cannot be cancelled now") from exc
    call.session.refresh(run)
    return to_task(run)


def _unsupported(call: _Call, params: dict[str, Any]) -> dict[str, Any]:
    raise a2a_error("UNSUPPORTED_OPERATION", "SCF does not implement this operation")


def _no_push(call: _Call, params: dict[str, Any]) -> dict[str, Any]:
    raise a2a_error("PUSH_NOTIFICATION_NOT_SUPPORTED", "SCF sends no push notifications")


#: Every operation A2A v1.0.1 defines for JSON-RPC (§9.4).
OPERATIONS: dict[str, Callable[[_Call, dict[str, Any]], dict[str, Any]]] = {
    "SendMessage": send_message,
    "GetTask": get_task,
    "ListTasks": list_tasks,
    "CancelTask": cancel_task,
    "SendStreamingMessage": _unsupported,
    "SubscribeToTask": _unsupported,
    "GetExtendedAgentCard": _unsupported,
    "CreateTaskPushNotificationConfig": _no_push,
    "GetTaskPushNotificationConfig": _no_push,
    "ListTaskPushNotificationConfigs": _no_push,
    "DeleteTaskPushNotificationConfig": _no_push,
}


@card_router.get(CARD_PATH)
def agent_card(
    settings: Annotated[Settings, Depends(get_settings)],
    session: Annotated[Session, Depends(get_db)],
) -> Response:
    """SCF's public Agent Card: the same for everyone, so it needs no credentials."""
    card = build_agent_card(settings.public_url)
    key = _card_key(session)
    if key is not None:
        card = sign_card(card, key, public_url=settings.public_url)
    return _public_json(card, key)


@card_router.get(JWKS_PATH)
def card_keys(session: Annotated[Session, Depends(get_db)]) -> Response:
    """The public key the Agent Card is signed with; no keys when it is unsigned (#212)."""
    key = _card_key(session)
    return _public_json(jwk_set(key), key)


def _card_key(session: Session) -> SigningKey | None:
    """The key to sign with; ``None`` serves the card without a signature."""
    try:
        return existing_signing_key(session)
    # Malformed, stored under another master key, or the database cannot be read.
    except (KeyMaterialError, SQLAlchemyError):
        logger.exception("a2a: the Agent Card is served unsigned: its signing key cannot be read")
        return None


def _public_json(value: dict[str, Any], key: SigningKey | None) -> Response:
    body = json.dumps(value, ensure_ascii=False).encode()
    etag = f'"{hashlib.sha256(body).hexdigest()}"'
    max_age = 3600 if key else 60  # without a key, look again soon: it may only be unreadable now
    headers = {"Cache-Control": f"public, max-age={max_age}", "ETag": etag}
    return Response(body, media_type="application/json", headers=headers)


@router.post(INTERFACE_PATH)
async def a2a_endpoint(request: Request, call: Annotated[_Call, Depends()]) -> Response:
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return JSONResponse({"detail": "request body too large"}, status.HTTP_413_CONTENT_TOO_LARGE)
    try:
        message = parse_message(body)
    except JsonRpcError as exc:
        return JSONResponse(failure(exc.request_id, exc.code, exc.message))
    if not message.needs_reply:
        return Response(status_code=status.HTTP_202_ACCEPTED)
    try:
        # An empty or missing version means 0.3 (§3.6.2), which SCF does not speak.
        version = request.headers.get("a2a-version") or request.query_params.get("A2A-Version")
        if version != A2A_VERSION:
            raise a2a_error("VERSION_NOT_SUPPORTED", f"send A2A-Version: {A2A_VERSION}")
        media_type = request.headers.get("content-type", "application/json").partition(";")[0]
        if media_type.strip().lower() != "application/json":
            raise a2a_error("CONTENT_TYPE_NOT_SUPPORTED", "send Content-Type: application/json")
        try:
            json.dumps(message.params, ensure_ascii=False).encode()
        except UnicodeEncodeError:
            raise invalid("params", "must be valid Unicode text") from None
        operation = OPERATIONS.get(message.method or "")
        if operation is None:
            raise JsonRpcError(METHOD_NOT_FOUND, "method not found")
        result = await run_in_threadpool(operation, call, message.params)
    except JsonRpcError as exc:
        return JSONResponse(
            failure(message.request_id, exc.code, exc.message, exc.data), exc.http_status
        )
    except Exception:  # never leak internals over the wire
        logger.exception("a2a: %s failed", message.method)
        return JSONResponse(failure(message.request_id, INTERNAL_ERROR, "internal error"))
    return JSONResponse(success(message.request_id, result))


__all__ = ["OPERATIONS", "card_router", "get_a2a_audit_log", "router"]
