"""Alert ingest router (F17).

``POST /integrations/alerts/{provider}/webhook`` is **signature-verified, not
authenticated** (untrusted intake): the provider signs the exact raw bytes, so
the handler reads the raw body and verifies it with the alert secret of the
workspace named in ``workspace_id`` (#321), stored in that workspace's vault
through ``PUT /integrations/alerts/{provider}/webhook-secret``. The
process-wide ``FORGE_<PROVIDER>_WEBHOOK_SECRET`` is a fallback only in
development. A delivery that no secret of that workspace signed, including one
replayed with another workspace's id, is refused (401) with no state change.
Duplicate deliveries are skipped idempotently.

``POST /integrations/alerts/manual`` is the authenticated, member+ manual-declare
path (an alert without an external provider).

Workspace routing for the unauthenticated webhook is via explicit
``workspace_id`` + ``project_id`` query params; the workspace's own secret is
what binds a delivery to it.
"""

from __future__ import annotations

import contextlib
import hashlib
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from sqlalchemy.orm import Session

from scf_api.auth.rbac import Permission
from scf_api.auth.service import AuthService, AuthServiceDep
from scf_api.auth.vault import SecretNotFoundError
from scf_api.deps import DbSession, Principal, SettingsDep
from scf_api.routers._rbac import require_permission
from scf_api.routers.incidents import (
    IncidentServiceRegistry,
    _view,
    get_incident_registry,
    infer_deployment,
    require_own_deployment,
    require_own_project,
    store_deployment_link,
)
from scf_api.schemas.incidents import (
    AlertAccepted,
    IncidentView,
    ManualAlertRequest,
)
from scf_api.services.incident_service import IncidentRecord, IncidentService
from scf_board.incidents.alert import derive_dedup_key
from scf_contracts.enums import APIKeyKind
from scf_contracts.incident import AlertProvider, IncidentAlert
from scf_integrations.alerts import get_alert_adapter

router = APIRouter(prefix="/integrations/alerts", tags=["alerts"])

WriterDep = Annotated[Principal, Depends(require_permission(Permission.WRITE))]
KeyManagerDep = Annotated[Principal, Depends(require_permission(Permission.MANAGE_KEYS))]
RegistryDep = Annotated[IncidentServiceRegistry, Depends(get_incident_registry)]

#: The process-wide secrets: a development fallback only (#321).
_SECRET_ATTR = {
    AlertProvider.PAGERDUTY: "pagerduty_webhook_secret",
    AlertProvider.DATADOG: "datadog_webhook_secret",
    AlertProvider.SENTRY: "sentry_webhook_secret",
    AlertProvider.GRAFANA: "grafana_webhook_secret",
}


def _provider(provider: str) -> AlertProvider:
    """The webhook provider named in the path; 404 for any other."""
    try:
        alert_provider = AlertProvider(provider)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown provider {provider!r}"
        ) from exc
    if alert_provider not in _SECRET_ATTR:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"provider {provider!r} has no webhook adapter",
        )
    return alert_provider


def _alert_deployment(
    session: Session,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    deployment_id: uuid.UUID | None,
    service: str | None,
    environment: str | None,
) -> tuple[uuid.UUID | None, bool]:
    """The deployment an alert names, else the one its service and environment infer (#483).

    Returns it and whether it was inferred; another workspace's deployment is refused.
    """
    if deployment_id is not None:
        require_own_deployment(session, deployment_id, workspace_id)
        return deployment_id, False
    found = infer_deployment(session, workspace_id, project_id, service, environment)
    return found, found is not None


def _link_new_incident(
    session: Session,
    service: IncidentService,
    workspace_id: uuid.UUID,
    record: IncidentRecord,
    created: bool,
    link: tuple[uuid.UUID | None, bool],
) -> None:
    """Link an incident the alert created; a duplicate alert leaves the open one as it is."""
    deployment_id, inferred = link
    if created and deployment_id is not None:
        service.link_deployment(record.id, deployment_id, inferred=inferred)
        store_deployment_link(session, workspace_id, record)


def _vault_name(provider: AlertProvider) -> str:
    return f"alert-webhook-{provider.value}"


def _stored_ids(
    service: AuthService, workspace_id: uuid.UUID, provider: AlertProvider
) -> list[uuid.UUID]:
    name = _vault_name(provider)
    return [s.id for s in service.vault.list_secrets(workspace_id) if s.name == name]


def _workspace_secrets(
    service: AuthService, workspace_id: uuid.UUID, provider: AlertProvider
) -> list[str]:
    """The workspace's own secrets for ``provider`` (two only while one replaces another)."""
    found = []
    for secret_id in _stored_ids(service, workspace_id, provider):
        with contextlib.suppress(SecretNotFoundError):  # replaced or cleared meanwhile
            found.append(service.vault.get_secret(workspace_id, secret_id))
    return found


def _drop(service: AuthService, workspace_id: uuid.UUID, secret_ids: list[uuid.UUID]) -> None:
    for secret_id in secret_ids:
        with contextlib.suppress(SecretNotFoundError):  # a concurrent call removed it first
            service.vault.delete_secret(workspace_id, secret_id)


class AlertWebhookSecretIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    secret: SecretStr = Field(min_length=16)


async def _secret_body(request: Request) -> AlertWebhookSecretIn:
    """The body, validated here: FastAPI's own 422 would echo the secret."""
    try:
        return AlertWebhookSecretIn.model_validate_json(await request.body())
    except ValidationError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail='expected {"secret": <at least 16 characters>} and nothing else',
        ) from None


SecretBody = Annotated[AlertWebhookSecretIn, Depends(_secret_body)]


@router.put("/{provider}/webhook-secret", status_code=status.HTTP_204_NO_CONTENT)
def set_alert_webhook_secret(
    principal: KeyManagerDep, provider: str, body: SecretBody, service: AuthServiceDep
) -> Response:
    """Store the workspace's signing secret for ``provider``, replacing any before (#321).

    The secret is never returned.
    """
    alert_provider = _provider(provider)
    secret = body.secret.get_secret_value()
    existing = _stored_ids(service, principal.workspace_id, alert_provider)
    # New first, then the old: a delivery always finds a secret to verify with.
    service.vault.put_secret(
        workspace_id=principal.workspace_id,
        name=_vault_name(alert_provider),
        secret=secret,
        kind=APIKeyKind.INTEGRATION_TOKEN,
        provider=alert_provider.value,
    )
    _drop(service, principal.workspace_id, existing)
    service.audit.redactor.register_known_secret(secret)
    service.audit.emit(
        action="alert_webhook.secret_set",
        principal=principal,
        target_type="workspace",
        target_id=principal.workspace_id,
        details={"provider": alert_provider.value},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/{provider}/webhook-secret", status_code=status.HTTP_204_NO_CONTENT)
def clear_alert_webhook_secret(
    principal: KeyManagerDep, provider: str, service: AuthServiceDep
) -> Response:
    """Remove the workspace's secret: its deliveries from ``provider`` are refused (#321)."""
    alert_provider = _provider(provider)
    stored = _stored_ids(service, principal.workspace_id, alert_provider)
    _drop(service, principal.workspace_id, stored)
    service.audit.emit(
        action="alert_webhook.secret_cleared",
        principal=principal,
        target_type="workspace",
        target_id=principal.workspace_id,
        details={"provider": alert_provider.value},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/manual", response_model=IncidentView, status_code=status.HTTP_201_CREATED)
def ingest_manual_alert(
    principal: WriterDep,
    registry: RegistryDep,
    body: ManualAlertRequest,
    session: DbSession,
) -> IncidentView:
    """Declare an incident from a manual alert (authenticated, member+)."""
    ws = principal.workspace_id
    require_own_project(session, body.project_id, ws)
    link = _alert_deployment(
        session, ws, body.project_id, body.deployment_id, body.service, body.environment
    )
    alert = IncidentAlert(
        provider=AlertProvider.MANUAL,
        dedup_key=body.dedup_key or "",
        title=body.title,
        severity=body.severity,
        service=body.service,
        description=body.description,
    )
    alert = alert.model_copy(update={"dedup_key": derive_dedup_key(alert)})
    service = registry.for_workspace(principal.workspace_id)
    record, ingest_status = service.ingest_alert(
        alert=alert, project_id=body.project_id, actor=f"user:{principal.user_id}"
    )
    _link_new_incident(session, service, ws, record, ingest_status == "created_incident", link)
    return _view(service, record)


@router.post("/{provider}/webhook", status_code=status.HTTP_202_ACCEPTED)
async def ingest_alert(
    provider: str,
    request: Request,
    response: Response,
    settings: SettingsDep,
    registry: RegistryDep,
    auth: AuthServiceDep,
    workspace_id: Annotated[uuid.UUID, Query()],
    project_id: Annotated[uuid.UUID, Query()],
    session: DbSession,
    deployment_id: Annotated[uuid.UUID | None, Query()] = None,
    environment: Annotated[str | None, Query(max_length=128)] = None,
) -> AlertAccepted:
    """Ingest a provider alert webhook, verified with the named workspace's own secret.

    ``deployment_id`` links the incident it creates to that deployment; without it,
    ``environment`` and the alert's service link the environment's latest succeeded
    deployment of the service (#483).
    """
    alert_provider = _provider(provider)
    secrets = _workspace_secrets(auth, workspace_id, alert_provider)
    fallback = getattr(settings, _SECRET_ATTR[alert_provider], None)
    if not secrets and fallback and settings.environment == "development":
        secrets = [fallback]

    body = await request.body()
    headers = dict(request.headers)
    adapter = get_alert_adapter(alert_provider)
    # One answer whether the workspace has no secret or another one signed the delivery.
    if not any(adapter.verify(secret=s, body=body, headers=headers) for s in secrets):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid alert signature"
        )

    alert = adapter.normalize(body=body, headers=headers)
    # Before the delivery is recorded, so a refused one can be sent again.
    link = _alert_deployment(
        session, workspace_id, project_id, deployment_id, alert.service, environment
    )
    service = registry.for_workspace(workspace_id)

    # Idempotency: a duplicate delivery is skipped without re-processing.
    if alert.delivery_id and not service.register_delivery(provider, alert.delivery_id):
        return AlertAccepted(status="skipped")

    # The raw payload is not persisted beyond a redacted hash.
    _payload_hash = hashlib.sha256(body).hexdigest()
    record, ingest_status = service.ingest_alert(alert=alert, project_id=project_id, actor="system")
    created = ingest_status == "created_incident"
    _link_new_incident(session, service, workspace_id, record, created, link)
    response.status_code = status.HTTP_202_ACCEPTED
    return AlertAccepted(status=ingest_status, incident_id=record.id, incident_key=record.key)


__all__ = ["router"]
