"""OpenID Connect protocol surface (F33): SP-initiated login + callback.

The OIDC sibling of ``routers/saml.py``. ``GET /auth/oidc/{slug}/login`` mints a
``state`` / ``nonce`` / PKCE verifier, persists them in the one-shot transaction
store, and 302s to the IdP authorize endpoint. ``GET /auth/oidc/{slug}/callback``
consumes the transaction, exchanges the code, **validates** the returned ID
token (signature/iss/aud/exp/iat/nonce), JIT-provisions the user via the shared
``sso/provisioning.py`` path (identical to the SAML ACS), mints the SCF
session cookie, and redirects to the RelayState target.

Intentionally unauthenticated — the validated ID token *is* the authentication.
The workspace is resolved from the URL slug, never from token fields
(confused-deputy guard), exactly as the SAML surface does.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from scf_api.deps import DbSession, SettingsDep
from scf_api.routers.saml import _safe_next, start_session
from scf_api.settings import Settings
from scf_api.sso.config_service import SsoConfigService
from scf_api.sso.errors import OidcValidationError, SsoConfigError
from scf_api.sso.oidc import (
    InMemoryOidcStateStore,
    OidcClient,
    OidcTransaction,
    build_authorize_url,
    extract_identity,
    generate_pkce,
    new_nonce,
    new_state,
)
from scf_api.sso.provisioning import emit_sso_audit, link_or_jit_provision
from scf_contracts.enums import UserRole
from scf_db.models import OidcConfiguration, Workspace
from scf_db.models.enums import ExternalIdentityProvider

router = APIRouter(prefix="/auth/oidc", tags=["oidc"])

# Process-wide login-transaction store (single-process default; a Redis/DB store
# for multi-process deployments is parked — see scf_api.sso.oidc).
_state_store = InMemoryOidcStateStore()


def get_oidc_state_store() -> InMemoryOidcStateStore:
    """Dependency seam so tests inject a fresh store shared across login+callback."""
    return _state_store


def get_oidc_client() -> OidcClient:
    """Dependency seam so tests inject a client bound to a mock IdP transport."""
    return OidcClient()


StateStoreDep = Annotated[InMemoryOidcStateStore, Depends(get_oidc_state_store)]
OidcClientDep = Annotated[OidcClient, Depends(get_oidc_client)]

# The ``?error=`` codes the web sign-in screen explains. A failed callback sends the
# browser back with one of these, never the IdP's own text (#476).
CALLBACK_ERROR_CODES = frozenset(
    {"expired", "idp_error", "invalid_response", "not_allowed", "unavailable"}
)


def _callback_error_code(reason: str) -> str:
    if reason.startswith("idp_error:"):
        return "idp_error"
    if reason in {"missing_state", "invalid_state"}:
        return "expired"
    if reason == "provisioning_rejected":
        return "not_allowed"
    if reason == "oidc_config_error":
        return "unavailable"
    return "invalid_response"


def _sign_in_error_redirect(
    settings: Settings, code: str, next_path: str | None
) -> RedirectResponse:
    """303 to the web app's sign-in at ``next_path`` with ``?error=<code>``.

    The origin is always ``public_url``'s (the web and the API share it behind the
    proxy), and ``next_path`` goes through ``_safe_next``, so an off-origin ``next``
    falls back to ``/``.
    """
    scheme, netloc, _path, _query, _fragment = urlsplit(settings.public_url)
    target = urlsplit(_safe_next(next_path))
    query = [(k, v) for k, v in parse_qsl(target.query) if k != "error"] + [("error", code)]
    url = urlunsplit((scheme, netloc, target.path, urlencode(query), ""))
    return RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


def _load(
    session: Session, settings: Settings, slug: str
) -> tuple[Workspace, OidcConfiguration, SsoConfigService]:
    service = SsoConfigService(session, public_url=settings.public_url)
    try:
        pair = service.get_oidc_config_by_slug(slug)
    except OperationalError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="SSO realm unavailable (identity store unreachable)",
        ) from exc
    if pair is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown SSO realm")
    workspace, config = pair
    return workspace, config, service


def _require_enabled(config: OidcConfiguration) -> None:
    if not config.enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="SSO is disabled for this workspace"
        )


@router.get("/{slug}/login", summary="SP-initiated login (302 to the IdP)")
def oidc_login(
    slug: str,
    session: DbSession,
    settings: SettingsDep,
    client: OidcClientDep,
    store: StateStoreDep,
    next: Annotated[str | None, Query()] = None,
) -> RedirectResponse:
    _workspace, config, service = _load(session, settings, slug)
    _require_enabled(config)
    dto = service.oidc_config_dto(config)
    try:
        discovery = client.discover(dto)
    except SsoConfigError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={"error": "oidc_discovery_failed", "reason": str(exc)},
        ) from exc
    state, nonce = new_state(), new_nonce()
    verifier, challenge = generate_pkce()
    store.put(
        OidcTransaction(
            state=state,
            nonce=nonce,
            code_verifier=verifier,
            relay_state=_safe_next(next),
        ),
        settings.oidc_transaction_ttl_seconds,
    )
    authorize_url = build_authorize_url(
        discovery,
        client_id=dto.client_id,
        redirect_uri=service.oidc_urls(slug)["redirect_uri"],
        scopes=list(dto.scopes),
        state=state,
        nonce=nonce,
        code_challenge=challenge,
    )
    return RedirectResponse(url=authorize_url, status_code=status.HTTP_302_FOUND)


@router.get("/{slug}/callback", summary="OIDC authorization-code callback")
def oidc_callback(
    request: Request,
    slug: str,
    session: DbSession,
    settings: SettingsDep,
    client: OidcClientDep,
    store: StateStoreDep,
    state: Annotated[str | None, Query()] = None,
    code: Annotated[str | None, Query()] = None,
    error: Annotated[str | None, Query()] = None,
) -> RedirectResponse:
    # A browser lands on the web sign-in screen with an error code; an API client
    # (``Accept: application/json``) keeps the JSON error.
    try:
        workspace, config, service = _load(session, settings, slug)
        _require_enabled(config)
    except HTTPException:
        if _wants_json(request):
            raise
        return _sign_in_error_redirect(settings, "unavailable", None)
    now = datetime.now(UTC)
    next_path: str | None = None

    def _login_failed(
        reason: str, http_status: int = status.HTTP_400_BAD_REQUEST
    ) -> RedirectResponse:
        emit_sso_audit(
            session,
            workspace_id=workspace.id,
            action="sso.login_failed",
            actor_type="idp",
            result="failure",
            details={"reason": reason, "protocol": "oidc"},
        )
        session.commit()
        if _wants_json(request):
            raise HTTPException(
                status_code=http_status,
                detail={"error": "oidc_login_failed", "reason": reason},
            )
        return _sign_in_error_redirect(settings, _callback_error_code(reason), next_path)

    if error:
        return _login_failed(f"idp_error:{error}")
    if not state:
        return _login_failed("missing_state")
    txn = store.consume(state)
    if txn is None:
        return _login_failed("invalid_state")
    next_path = txn.relay_state
    if not code:
        return _login_failed("missing_code")

    dto = service.oidc_config_dto(config)
    try:
        discovery = client.discover(dto)
        tokens = client.exchange_code(
            discovery,
            code=code,
            redirect_uri=service.oidc_urls(slug)["redirect_uri"],
            client_id=dto.client_id,
            client_secret=service.decrypt_oidc_secret(config),
            code_verifier=txn.code_verifier,
        )
        claims = client.validate_id_token(
            str(tokens["id_token"]),
            discovery=discovery,
            client_id=dto.client_id,
            nonce=txn.nonce,
            clock_skew_seconds=settings.oidc_clock_skew_seconds,
            now=now,
        )
        identity = extract_identity(claims, dto)
    except OidcValidationError as exc:
        return _login_failed(exc.reason)
    except SsoConfigError:
        return _login_failed("oidc_config_error", status.HTTP_502_BAD_GATEWAY)

    try:
        user = link_or_jit_provision(
            session=session,
            config=config,
            identity=identity,
            provider=ExternalIdentityProvider.OIDC,
        )
    except SsoConfigError:
        return _login_failed("provisioning_rejected", status.HTTP_403_FORBIDDEN)

    emit_sso_audit(
        session,
        workspace_id=workspace.id,
        action="sso.login",
        actor_id=user.id,
        actor_type="user",
        target_type="user",
        target_id=user.id,
        details={"protocol": "oidc"},
    )
    session.commit()
    return start_session(
        settings,
        workspace_id=workspace.id,
        user_id=user.id,
        role=UserRole(user.role.value),
        next_path=txn.relay_state,
        now=now,
        label="sso-session",
    )
