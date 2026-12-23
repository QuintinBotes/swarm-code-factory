"""External PM-adapter router (F18), mounted at ``/integrations/pm``.

Connection management (admin), health probe, link listing (members), and the
signature/secret-verified webhook intake route, one path per provider (no bearer). All queries are
workspace-scoped (cross-workspace ids -> 404, no existence leak).

An accepted webhook now completes the inbound loop: the service persists the
delivery and enqueues the worker board-write task ``scf.pm.process_webhook``
(``scf_worker.tasks.pm_sync`` — re-fetch through the provider adapter, then
``PMSyncEngine.sync_in`` onto the F01 Postgres board substrate, workspace-scoped
and idempotent on redelivery; see the ``pm_service`` docstring).

Still parked: OAuth code-exchange routes, ``backfill`` enqueue, the manual
conflict ``resolve`` execution, and the outbound ``activity_events`` scan.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from functools import lru_cache
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from scf_api.auth.rbac import Permission
from scf_api.auth.service import AuthService, AuthServiceDep
from scf_api.deps import Principal
from scf_api.routers._rbac import require_permission
from scf_api.schemas.pm import (
    PMConnectionDetail,
    PMConnectionPatch,
    PMConnectionResponse,
    PMConnectionWithSecret,
    PMDispatchConfig,
    PMDispatchState,
    PMLinkResponse,
    PMQueueEntryResponse,
    PMWebhookSecretIn,
)
from scf_api.services.pm_service import (
    DEFAULT_WEBHOOK_WINDOW_MINUTES,
    PMAddressRefused,
    PMConfigRefused,
    PMConflictExists,
    PMConnectionNotFound,
    PMConnectionService,
    webhook_url,
)
from scf_contracts.legacy_names import LEGACY_PM_SECRET_HEADER, PM_SECRET_HEADER
from scf_contracts.pm import PMConnectionConfig, PMProvider
from scf_db.models.enums import PMSyncState
from scf_db.models.pm import PMConnection
from scf_integrations.pm.monday.webhooks import challenge_of

router = APIRouter(prefix="/integrations/pm", tags=["integrations", "pm"])

AdminDep = Annotated[Principal, Depends(require_permission(Permission.MANAGE_SECRETS))]
WriterDep = Annotated[Principal, Depends(require_permission(Permission.WRITE))]
ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]
WorkspaceAdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]


@lru_cache(maxsize=1)
def _default_service() -> PMConnectionService:
    from scf_api.auth.service import get_auth_service
    from scf_api.db import get_session_factory
    from scf_api.observability.audit import AuditLog

    return PMConnectionService(
        session_factory=get_session_factory(),
        vault=get_auth_service().vault,
        audit=AuditLog(),
    )


def get_pm_service() -> PMConnectionService:
    """Injectable service dependency (tests override with SQLite + fixtures)."""
    return _default_service()


PMServiceDep = Annotated[PMConnectionService, Depends(get_pm_service)]


def _to_response(service: PMConnectionService, conn: PMConnection) -> PMConnectionResponse:
    resp = PMConnectionResponse.model_validate(conn)
    try:
        dispatch = PMDispatchConfig.model_validate((conn.config or {}).get("dispatch") or {})
    except ValidationError:
        dispatch = PMDispatchConfig()
    until = (conn.config or {}).get("webhook_setup_until")
    resp = resp.model_copy(
        update={
            "has_credential": bool(conn.credential_ref),
            "has_webhook_secret": bool(conn.webhook_secret_ref),
            "dispatch": dispatch,
            "webhook_url": webhook_url(conn),
            "webhook_setup_until": datetime.fromisoformat(until) if until else None,
        }
    )
    return resp


def _audit_webhook(
    auth: AuthService, principal: Principal, connection: PMConnectionResponse, action: str
) -> None:
    auth.audit.emit(
        action=f"pm_webhook.{action}",
        principal=principal,
        target_type="pm_connection",
        target_id=connection.id,
        details={"provider": connection.provider.value},
    )


def _show_webhook_secret_once(
    connection: PMConnectionResponse,
    secret: str,
    principal: Principal,
    auth: AuthService,
    response: Response,
) -> PMConnectionWithSecret:
    """Answer with a webhook secret just made; no other route returns it (#1075)."""
    response.headers["Cache-Control"] = "no-store"  # the secret: no replay store keeps it
    auth.audit.redactor.register_known_secret(secret)
    _audit_webhook(auth, principal, connection, "secret_set")
    return PMConnectionWithSecret(**connection.model_dump(), webhook_secret=secret)


# --------------------------------------------------------------------------- #
# connections                                                                  #
# --------------------------------------------------------------------------- #


@router.post("/connections", response_model=PMConnectionWithSecret, status_code=201)
def create_connection(
    config: PMConnectionConfig,
    principal: AdminDep,
    service: PMServiceDep,
    auth: AuthServiceDep,
    response: Response,
) -> PMConnectionWithSecret:
    """Connect a board. The answer shows the webhook secret, this once."""
    try:
        conn = service.create(principal.workspace_id, config)
    except PMConflictExists as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except PMConnectionNotFound as exc:
        raise HTTPException(status_code=404, detail="project not found") from exc
    except PMAddressRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"external_base_url: {exc}"
        ) from exc
    except PMConfigRefused as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"invalid dispatch config: {exc.errors()[0]['msg']}",
        ) from exc
    except ValueError as exc:  # allowed senders not in the provider's user id format
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"invalid dispatch config: {exc}",
        ) from exc
    secret = service.webhook_secret(conn)
    assert secret is not None  # stored by create
    return _show_webhook_secret_once(_to_response(service, conn), secret, principal, auth, response)


@router.post("/connections/{connection_id}/webhook-secret", response_model=PMConnectionWithSecret)
def replace_webhook_secret(
    connection_id: uuid.UUID,
    principal: AdminDep,
    service: PMServiceDep,
    auth: AuthServiceDep,
    response: Response,
) -> PMConnectionWithSecret:
    """Make a new webhook secret and show it, this once. The old one stops working at once."""
    try:
        conn, secret = service.replace_webhook_secret(principal.workspace_id, connection_id)
    except PMConnectionNotFound as exc:
        raise HTTPException(status_code=404, detail="connection not found") from exc
    return _show_webhook_secret_once(_to_response(service, conn), secret, principal, auth, response)


@router.put("/connections/{connection_id}/webhook-secret", response_model=PMConnectionResponse)
def enter_webhook_secret(
    connection_id: uuid.UUID,
    body: PMWebhookSecretIn,
    principal: AdminDep,
    service: PMServiceDep,
    auth: AuthServiceDep,
) -> PMConnectionResponse:
    """Keep the secret that the provider made (ClickUp, Linear, Trello, monday.com).

    It replaces the one there was and is never shown again.
    """
    secret = body.secret.get_secret_value()
    auth.audit.redactor.register_known_secret(secret)
    try:
        conn, _ = service.replace_webhook_secret(principal.workspace_id, connection_id, secret)
    except PMConnectionNotFound as exc:
        raise HTTPException(status_code=404, detail="connection not found") from exc
    except PMConfigRefused as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    answer = _to_response(service, conn)
    _audit_webhook(auth, principal, answer, "secret_set")
    return answer


@router.post("/connections/{connection_id}/webhook-setup", response_model=PMConnectionResponse)
def start_webhook_setup(
    connection_id: uuid.UUID, principal: AdminDep, service: PMServiceDep, auth: AuthServiceDep
) -> PMConnectionResponse:
    """Answer the next set-up request of Asana or monday.com, once, for a few minutes."""
    try:
        conn = service.start_webhook_setup(principal.workspace_id, connection_id)
    except PMConnectionNotFound as exc:
        raise HTTPException(status_code=404, detail="connection not found") from exc
    except PMConfigRefused as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    answer = _to_response(service, conn)
    _audit_webhook(auth, principal, answer, "setup_started")
    return answer


@router.get("/connections", response_model=list[PMConnectionResponse])
def list_connections(principal: ReaderDep, service: PMServiceDep) -> list[PMConnectionResponse]:
    return [_to_response(service, c) for c in service.list(principal.workspace_id)]


@router.get("/connections/{connection_id}", response_model=PMConnectionDetail)
def get_connection(
    connection_id: uuid.UUID, principal: ReaderDep, service: PMServiceDep
) -> PMConnectionDetail:
    try:
        conn = service.get(principal.workspace_id, connection_id)
    except PMConnectionNotFound as exc:
        raise HTTPException(status_code=404, detail="connection not found") from exc
    base = _to_response(service, conn)
    last_webhook_at = service.last_webhook_at(connection_id)
    return PMConnectionDetail(
        **base.model_dump(),
        link_counts=service.link_counts(connection_id),
        last_webhook_at=last_webhook_at,
        last_polled_at=conn.last_polled_at,
        webhook_degraded=service.webhook_degraded(conn, last_webhook_at),
        webhook_window_minutes=(conn.config or {}).get("webhook_window_minutes")
        or DEFAULT_WEBHOOK_WINDOW_MINUTES,
        missed_triggers=conn.missed_triggers or [],
    )


@router.patch("/connections/{connection_id}", response_model=PMConnectionResponse)
def patch_connection(
    connection_id: uuid.UUID,
    patch: PMConnectionPatch,
    principal: AdminDep,
    service: PMServiceDep,
) -> PMConnectionResponse:
    try:
        conn = service.patch(
            principal.workspace_id,
            connection_id,
            name=patch.name,
            status_map=patch.status_map,
            priority_map=patch.priority_map,
            field_map=patch.field_map,
            sync_direction=patch.sync_direction,
            conflict_policy=patch.conflict_policy,
            dispatch=patch.dispatch,
            enabled=patch.enabled,
            webhook_window_minutes=patch.webhook_window_minutes,
            generic_config=patch.generic_config,
        )
    except PMConnectionNotFound as exc:
        raise HTTPException(status_code=404, detail="connection not found") from exc
    except PMConfigRefused as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except ValueError as exc:  # allowed senders not in the provider's user id format
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"invalid dispatch config: {exc}",
        ) from exc
    return _to_response(service, conn)


@router.delete("/connections/{connection_id}", response_model=PMConnectionResponse)
def disconnect_connection(
    connection_id: uuid.UUID, principal: AdminDep, service: PMServiceDep
) -> PMConnectionResponse:
    try:
        conn = service.disconnect(principal.workspace_id, connection_id)
    except PMConnectionNotFound as exc:
        raise HTTPException(status_code=404, detail="connection not found") from exc
    return _to_response(service, conn)


@router.post("/connections/{connection_id}/test")
async def test_connection(
    connection_id: uuid.UUID, principal: AdminDep, service: PMServiceDep
) -> dict:
    try:
        health = await service.test_connection(principal.workspace_id, connection_id)
    except PMConnectionNotFound as exc:
        raise HTTPException(status_code=404, detail="connection not found") from exc
    return health.model_dump()


@router.get("/connections/{connection_id}/links", response_model=list[PMLinkResponse])
def list_links(
    connection_id: uuid.UUID,
    principal: ReaderDep,
    service: PMServiceDep,
    state: PMSyncState | None = None,
) -> list[PMLinkResponse]:
    try:
        links = service.list_links(principal.workspace_id, connection_id, state=state)
    except PMConnectionNotFound as exc:
        raise HTTPException(status_code=404, detail="connection not found") from exc
    return [PMLinkResponse.model_validate(link) for link in links]


@router.get("/connections/{connection_id}/queue", response_model=list[PMQueueEntryResponse])
def list_queue(
    connection_id: uuid.UUID, principal: ReaderDep, service: PMServiceDep
) -> list[PMQueueEntryResponse]:
    """Labelled issues waiting for a dispatch slot, in pick order, with why each waits."""
    try:
        entries = service.list_queue(principal.workspace_id, connection_id)
    except PMConnectionNotFound as exc:
        raise HTTPException(status_code=404, detail="connection not found") from exc
    return [PMQueueEntryResponse.model_validate(entry) for entry in entries]


# --------------------------------------------------------------------------- #
# dispatch pause (#393)                                                        #
# --------------------------------------------------------------------------- #


def _dispatch_state(service: PMConnectionService, workspace_id: uuid.UUID) -> PMDispatchState:
    pause = service.dispatch_pause(workspace_id)
    if pause is None:
        return PMDispatchState(paused=False)
    return PMDispatchState(
        paused=True,
        reason=pause.reason,
        paused_by=pause.paused_by,
        paused_at=pause.paused_at,
        run_id=pause.run_id,
    )


@router.get("/dispatch", response_model=PMDispatchState)
def get_dispatch_state(principal: ReaderDep, service: PMServiceDep) -> PMDispatchState:
    """Whether issue dispatch is paused for the workspace, and why."""
    return _dispatch_state(service, principal.workspace_id)


@router.post("/dispatch/resume", response_model=PMDispatchState)
def resume_dispatch(principal: WorkspaceAdminDep, service: PMServiceDep) -> PMDispatchState:
    """Resume issue dispatch; the worker then starts queued issues up to each cap."""
    service.resume_dispatch(principal.workspace_id, actor=f"user:{principal.user_id}")
    return _dispatch_state(service, principal.workspace_id)


# --------------------------------------------------------------------------- #
# webhook intake (no bearer; verified by signature/secret)                     #
# --------------------------------------------------------------------------- #


# The header that carries each provider's webhook authenticity proof. A delivery
# lacking it is rejected up-front (cheap, no DB) as unsigned: both correct
# security behaviour and what keeps a bare/unsigned probe from reaching storage.
# ``generic`` is absent: its signature scheme lives in a per-connection config.
# Jira and monday.com send the shared secret under either name until 0.2.0.
_PM_SECRET = (PM_SECRET_HEADER, LEGACY_PM_SECRET_HEADER)
_SIGNATURE_HEADERS: dict[PMProvider, tuple[str, ...]] = {
    PMProvider.jira: _PM_SECRET,
    PMProvider.linear: ("linear-signature",),
    PMProvider.asana: ("x-hook-signature",),
    PMProvider.monday: ("authorization", *_PM_SECRET),
    PMProvider.github_projects: ("x-hub-signature-256",),
    PMProvider.github_issues: ("x-hub-signature-256",),
    PMProvider.clickup: ("x-signature",),
    PMProvider.trello: ("x-trello-webhook",),
    PMProvider.gitlab: ("x-gitlab-token",),
}
#: Their documentation asks for 200, and they stop sending after other answers.
_WANTS_200 = frozenset({PMProvider.asana, PMProvider.linear})


@router.api_route(
    "/webhooks/{provider}/{connection_id}", methods=["GET", "HEAD"], include_in_schema=False
)
def webhook_address_exists(provider: PMProvider, connection_id: uuid.UUID) -> Response:
    """Trello asks this before it makes a webhook. The answer says nothing about the connection."""
    return Response(status_code=200)


def _answer_handshake(
    provider: PMProvider,
    connection_id: uuid.UUID,
    body: bytes,
    headers: dict[str, str],
    service: PMConnectionService,
) -> Response | None:
    """The answer to a new webhook's first request, or ``None`` when this isn't one."""
    secret = challenge = None
    if provider is PMProvider.asana and "x-hook-signature" not in headers:
        secret = headers.get("x-hook-secret")
    elif provider is PMProvider.monday:
        challenge = challenge_of(body)
    if secret is None and challenge is None:
        return None
    connection = service.get_connection_any_workspace(connection_id)
    if (
        connection is None
        or connection.provider.value != provider.value
        or len(secret or "") > 512
        or not service.accept_handshake(connection_id, secret=secret)
    ):
        raise HTTPException(status_code=401, detail="no webhook set-up is waiting for this")
    kept = {"Cache-Control": "no-store"}  # the secret: no replay store keeps it
    if secret is not None:
        return Response(status_code=200, headers={**kept, "X-Hook-Secret": secret})
    return JSONResponse({"challenge": challenge}, headers=kept)


@router.post("/webhooks/{provider}/{connection_id}")
async def webhook(
    provider: PMProvider, connection_id: uuid.UUID, request: Request, service: PMServiceDep
) -> Response:
    names = _SIGNATURE_HEADERS.get(provider)
    if names is None:
        raise HTTPException(status_code=404, detail="no webhook intake for this provider")
    body = await request.body()
    headers = {k.lower(): v for k, v in request.headers.items()}
    if (answer := _answer_handshake(provider, connection_id, body, headers, service)) is not None:
        return answer
    if not any(request.headers.get(name) for name in names):
        raise HTTPException(status_code=401, detail="missing webhook signature")
    connection = service.get_connection_any_workspace(connection_id)
    if connection is None or connection.provider.value != provider.value:
        raise HTTPException(status_code=404, detail="connection not found")
    code, _event = service.receive_webhook(connection, body, headers)
    if code == 401:
        raise HTTPException(status_code=401, detail="invalid signature")
    return Response(status_code=200 if provider in _WANTS_200 else 202)
