"""Integration SDK router (Task 1.13 — integration-sdk; wired in Phase 2 Task 2.1).

GitHub (repo sync, PRs, CI webhooks) and Slack notifications.

* ``POST /integration/github/repos/{connection_id}/sync`` — sync a connected repo.
* ``POST /integration/github/pull-requests``               — open a pull request.
* ``POST /integration/github/webhooks``                    — ingest a GitHub
  webhook and return the parsed :class:`~scf_contracts.CIStatus` (pure; the
  only route outside the principal dependency so provider callbacks reach it).
* ``POST /integration/slack/notify``                       — send a Slack message.
* ``PUT|DELETE /integration/github/app-credentials``        — set or clear the
  workspace's GitHub App credentials, which its agent runs use (#186).
* ``POST|GET /integration/repositories`` and ``GET|PATCH|DELETE
  /integration/repositories/{connection_id}`` — the repositories the workspace
  works on, stored in ``repository_connection`` (#372).

The GitHub/Slack clients are built from configuration and injected via FastAPI
dependencies, so tests drive them with an ``httpx.MockTransport`` (no live calls)
and production supplies real BYOK credentials. Upstream client failures map to
HTTP 502. The webhook parser is fully offline (no network).
"""

from __future__ import annotations

import contextlib
import json
import logging
import uuid
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated, Any
from urllib.parse import parse_qs

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
)
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.rbac import Permission
from scf_api.auth.service import AuthService, AuthServiceDep
from scf_api.auth.vault import SecretNotFoundError
from scf_api.db import get_db, get_session_factory
from scf_api.deps import DbSession, Principal, SettingsDep
from scf_api.observability.audit import AuditCategory, AuditLog
from scf_api.observability.redaction import redact_mapping, redact_text
from scf_api.routers._rbac import require_permission
from scf_api.routers.agent import AgentRunStore, get_agent_store
from scf_api.schemas.repositories import RepositoryCreate, RepositoryOut, RepositoryPatch
from scf_api.services.audit import SqlAuditWriter
from scf_api.services.change_outcomes import (
    ClientFactory,
    Integration,
    Revision,
    integration_for_delivery,
    record_change_event,
    record_revision,
    revision_for_review,
)
from scf_api.services.context_service import (
    record_pull_request_outcome,
    resolve_run_for_pull_request,
)
from scf_api.services.pull_request_status import workspace_github_client
from scf_api.services.pushed_sync import sync_pushed_sources
from scf_api.services.repositories import (
    NO_APP,
    RepositoryExists,
    RepositoryNotFound,
    RepositoryRefused,
    create_repository,
    find_repository,
    list_repositories,
    update_repository,
    workspace_app,
)
from scf_api.services.slack_digest import (
    DigestSettingIn,
    DigestSettingOut,
    PagingSettingIn,
    PagingSettingOut,
)
from scf_api.services.workflow_gate_hook import EngineFactory, _default_engine_factory
from scf_api.settings import Settings, get_settings
from scf_contracts import (
    ApprovalRequest,
    CIStatus,
    HealthResult,
    PullRequest,
    PullRequestRequest,
    RepositoryConnection,
    RepoSyncResult,
    SlackDeliveryResult,
    SlackMessage,
    WebhookEvent,
)
from scf_contracts.audit import AuditEvent
from scf_contracts.enums import APIKeyKind, ApprovalStatus, RepoProvider
from scf_db.models import AgentRun, PagingSetting, SlackDigestSetting
from scf_db.models.enums import RepoProvider as DbRepoProvider
from scf_integrations import (
    AuditSink,
    GitHubAuditEvent,
    GitHubClient,
    GitHubError,
    SlackError,
    SlackNotifier,
    load_private_key,
    parse_github_webhook,
    parse_slack_interaction,
    verify_github_signature,
    verify_slack_signature,
)
from scf_integrations.github_auth import WORKSPACE_SECRET_NAME, build_app_jwt
from scf_workflow.temporal.payloads import EVENT_CHANGES_REQUESTED

logger = logging.getLogger("scf_api.routers.integration")

router = APIRouter(
    prefix="/integration",
    tags=["integration"],
)

# Authorization: syncing a repo, opening a PR, and sending a Slack message are
# all WRITE operations (a read-only viewer is denied). The webhook route is
# deliberately ungated by RBAC — it is authenticated by HMAC signature instead.
WriteGate = Depends(require_permission(Permission.WRITE))
WriterDep = Annotated[Principal, Depends(require_permission(Permission.WRITE))]
ReadGate = Depends(require_permission(Permission.READ))
ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]
AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]
KeyManagerDep = Annotated[Principal, Depends(require_permission(Permission.MANAGE_KEYS))]


# --------------------------------------------------------------------------- #
# Repository connections (database-backed, per workspace; #372)                #
# --------------------------------------------------------------------------- #


def get_repository_host_transport() -> httpx.BaseTransport | None:
    """The HTTP transport for code-host lookups: the real network (override in tests)."""
    return None


SessionDep = Annotated[Session, Depends(get_db)]
HostTransportDep = Annotated[httpx.BaseTransport | None, Depends(get_repository_host_transport)]


# --------------------------------------------------------------------------- #
# Client dependencies (overridable for tests / BYOK swap)                      #
# --------------------------------------------------------------------------- #


@lru_cache(maxsize=1)
def _integration_audit_log() -> AuditLog:
    """Process-wide audit log for integration operations (swappable in tests)."""
    return AuditLog()


def get_integration_audit_log() -> AuditLog:
    """Return the process-wide integration audit log (override in tests via DI)."""
    return _integration_audit_log()


AuditLogDep = Annotated[AuditLog, Depends(get_integration_audit_log)]


def _github_audit_sink(audit_log: AuditLog) -> AuditSink:
    """Adapt a :class:`GitHubAuditEvent` onto the immutable audit log.

    Redaction is the single source of truth here (HARD-01 §8): ``detail`` runs
    through :func:`redact_text` and the metadata mapping through
    :func:`redact_mapping` so a token/JWT/PEM that ever slipped into a message is
    scrubbed before it can reach an audit row.
    """

    def _sink(event: GitHubAuditEvent) -> None:
        audit_log.record(
            category=AuditCategory.INTEGRATION,
            action=f"github.{event.action}",
            target=event.repo,
            status=event.status,
            payload_hash=event.payload_hash,
            latency_ms=event.latency_ms,
            detail=redact_text(event.detail) if event.detail else None,
            metadata=redact_mapping(
                {"status_code": event.status_code} if event.status_code else {}
            ),
        )

    return _sink


@lru_cache(maxsize=1)
def _github_client_singleton() -> GitHubClient | None:
    """Build the process-wide GitHub client from configuration.

    Prefers real GitHub App auth (JWT + minted installation tokens) when
    ``github_app_id`` + ``github_installation_id`` are configured; falls back to
    a static ``github_token`` for dev/back-compat. Returns ``None`` when neither
    is configured so write routes fail closed with ``501 Not Configured`` rather
    than silently faking a client.
    """
    settings = get_settings()
    if settings.github_app_id and settings.github_installation_id:
        try:
            private_key_pem = load_private_key(settings.github_app_private_key_path)
        except GitHubError:
            # Missing/unreadable key -> treat as not-configured (fail closed). The
            # error deliberately carries only the path, never the key (AC7).
            return None
        return GitHubClient.from_app(
            app_id=settings.github_app_id,
            private_key_pem=private_key_pem,
            installation_id=settings.github_installation_id,
            base_url=settings.github_api_url,
            audit_sink=_github_audit_sink(_integration_audit_log()),
        )
    if settings.github_token:
        return GitHubClient(token=settings.github_token, base_url=settings.github_api_url)
    return None


@lru_cache(maxsize=1)
def _slack_notifier_singleton() -> SlackNotifier:
    settings = get_settings()
    return SlackNotifier(
        token=settings.slack_token,
        default_channel=settings.slack_default_channel,
        max_retries=settings.slack_max_retries,
        retry_base_delay=settings.slack_retry_base_delay_seconds,
    )


class ApprovalStore:
    """In-memory approval queue that backs **only** the Slack integration.

    This is the Phase-2 in-memory approval store. Its HTTP surface (the legacy
    ``/approval/*`` router) was retired in favour of the DB-backed F36
    ``/approvals/*`` surface (``routers/approvals.py`` +
    ``scf_approval.ApprovalService``). The store itself survives here because
    the Slack integration is still wired to it and **cannot** be migrated to the
    F36 service within a bounded diff:

    * a Slack ``block_actions`` / ``chat.update`` callback is *unauthenticated*
      untrusted intake — it carries no SCF principal, only an approval id — so
      it needs :meth:`owner_of` to resolve the owning workspace from the id
      alone; ``ApprovalService`` deliberately exposes no such id-only lookup
      (every read demands a ``workspace_id``, and a cross-workspace id maps to
      not-found);
    * ``ApprovalService.resolve`` requires a domain ``Principal`` of
      ``kind="user"`` with a real SCF user UUID and a ``member``/``admin``
      role, and records that UUID as the decision's ``approver_user_id``; a Slack
      actor is a ``slack:<handle>`` string with no SCF-user mapping anywhere in
      the codebase, so it cannot satisfy the authorizer without forging identity;
    * :meth:`slack_notify_approval` hands the resolved request to
      :meth:`SlackNotifier.notify_approval`, which is typed to the frozen
      :class:`~scf_contracts.ApprovalRequest` contract — a different type than
      the F36 ``scf_approval.models.ApprovalRequest`` the service returns.

    Consumers (both in this module): :func:`slack_notify_approval`
    (``POST /integration/slack/approvals/{id}/notify``) reads via :meth:`get`;
    :func:`slack_interaction` (``POST /integration/slack/interactions``) resolves
    via :meth:`owner_of` then applies :meth:`decide`.

    Each request is tagged with the ``workspace_id`` that created it; every read
    and decision is scoped to a workspace so one tenant can never see, fetch, or
    decide another tenant's gates. ``ApprovalRequest`` carries no ``workspace_id``
    field (it is a frozen contract), so ownership is tracked alongside the items.

    Note: since the legacy ``POST /approval/requests`` route was removed, nothing
    populates this store in production — the Slack notify/decide flow below
    operates on an empty store until a writer is reintroduced (tests seed it
    directly). Kept pending migration of Slack interactivity to the DB-backed
    ``/approvals`` surface.
    """

    def __init__(self) -> None:
        self._items: dict[uuid.UUID, ApprovalRequest] = {}
        self._owner: dict[uuid.UUID, uuid.UUID] = {}

    def create(self, request: ApprovalRequest, *, workspace_id: uuid.UUID) -> ApprovalRequest:
        if request.id is None:
            request.id = uuid.uuid4()
        if request.created_at is None:
            request.created_at = datetime.now(UTC)
        self._items[request.id] = request
        self._owner[request.id] = workspace_id
        return request

    def get(self, approval_id: uuid.UUID, *, workspace_id: uuid.UUID) -> ApprovalRequest | None:
        if self._owner.get(approval_id) != workspace_id:
            return None
        return self._items.get(approval_id)

    def owner_of(self, approval_id: uuid.UUID) -> uuid.UUID | None:
        """Return the workspace that owns ``approval_id``, or ``None`` if unknown.

        Read-only, cross-tenant-safe resolution used by the Slack interactivity
        handler: a Slack ``block_actions`` callback is unauthenticated (it carries
        no SCF principal) and embeds only the approval id, so the handler must
        resolve the owning workspace before applying the decision through the
        normal workspace-scoped :meth:`decide` path. An unknown id yields
        ``None`` -> the handler no-ops (never leaks another tenant's gate).
        """
        return self._owner.get(approval_id)

    def decide(
        self,
        approval_id: uuid.UUID,
        *,
        workspace_id: uuid.UUID,
        status: ApprovalStatus,
        decided_by: str | None,
        reason: str | None,
    ) -> ApprovalRequest | None:
        request = self.get(approval_id, workspace_id=workspace_id)
        if request is None:
            return None
        request.status = status
        request.decided_by = decided_by
        request.decision_reason = reason
        request.decided_at = datetime.now(UTC)
        return request


@lru_cache(maxsize=1)
def _approval_store_singleton() -> ApprovalStore:
    return ApprovalStore()


def get_approval_store() -> ApprovalStore:
    """Return the process-wide Slack-integration approval store (override in tests)."""
    return _approval_store_singleton()


class SlackApprovalRefStore:
    """In-memory ``approval_id -> (channel, ts)`` back-reference for Slack posts.

    ``ApprovalRequest`` is a frozen contract (no ``slack_ts`` field), so — exactly
    as :class:`ApprovalStore` tracks workspace ownership *beside* the item rather
    than mutating the DTO — the resolved channel + message timestamp of an
    approval's Slack post are tracked here. The interactivity handler reads them
    to edit the original message in place (``chat.update``). The DB-backed store
    swaps in behind the same dependency.
    """

    def __init__(self) -> None:
        self._refs: dict[uuid.UUID, tuple[str, str]] = {}

    def record(self, approval_id: uuid.UUID, *, channel: str, ts: str) -> None:
        self._refs[approval_id] = (channel, ts)

    def get(self, approval_id: uuid.UUID) -> tuple[str, str] | None:
        return self._refs.get(approval_id)


@lru_cache(maxsize=1)
def _slack_ref_store_singleton() -> SlackApprovalRefStore:
    return SlackApprovalRefStore()


def get_slack_ref_store() -> SlackApprovalRefStore:
    """Return the process-wide Slack message-ref store (override in tests via DI)."""
    return _slack_ref_store_singleton()


def get_github_client_optional() -> GitHubClient | None:
    """Return the GitHub client, or ``None`` when GitHub is not configured."""
    return _github_client_singleton()


def get_github_client(
    client: Annotated[GitHubClient | None, Depends(get_github_client_optional)],
) -> GitHubClient:
    """Return the process-wide GitHub client, failing closed when unconfigured.

    Overridable in tests via DI. Unconfigured write routes get ``501`` rather
    than a silent no-auth client.
    """
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="GitHub integration is not configured",
        )
    return client


def get_slack_notifier() -> SlackNotifier:
    """Return the process-wide Slack notifier (override in tests via DI)."""
    return _slack_notifier_singleton()


def get_github_webhook_secret() -> str | None:
    """Return the configured GitHub webhook signing secret (overridable in tests)."""
    return get_settings().github_webhook_secret


def get_feedback_session_factory() -> sessionmaker[Session]:
    """Session factory for the webhook's PR-outcome feedback write (spec J).

    Separate (overridable) dependency, opened only for ``pull_request`` and
    ``pull_request_review`` deliveries, so the offline CI-parsing path never
    touches the database.
    """
    return get_session_factory()


def get_slack_signing_secret() -> str | None:
    """Return the configured Slack signing secret (overridable in tests).

    ``None`` -> the inbound Slack routes fail closed with ``501 Not Configured``:
    an unsigned/untrusted Slack callback is never processed.
    """
    return get_settings().slack_signing_secret


def get_review_client_factory() -> ClientFactory:
    """How a review delivery reaches GitHub with the run's workspace App (#387)."""
    return workspace_github_client


def get_review_engine_factory() -> EngineFactory:
    """The workflow engine a review's ``changes_requested`` is submitted to (#387)."""
    return _default_engine_factory


GitHubDep = Annotated[GitHubClient, Depends(get_github_client)]
ReviewClientDep = Annotated[ClientFactory, Depends(get_review_client_factory)]
ReviewEngineDep = Annotated[EngineFactory, Depends(get_review_engine_factory)]
SlackDep = Annotated[SlackNotifier, Depends(get_slack_notifier)]
WebhookSecretDep = Annotated[str | None, Depends(get_github_webhook_secret)]
FeedbackFactoryDep = Annotated[sessionmaker[Session], Depends(get_feedback_session_factory)]
SlackSigningSecretDep = Annotated[str | None, Depends(get_slack_signing_secret)]
ApprovalStoreDep = Annotated[ApprovalStore, Depends(get_approval_store)]
SlackRefStoreDep = Annotated[SlackApprovalRefStore, Depends(get_slack_ref_store)]
AgentRunStoreDep = Annotated[AgentRunStore, Depends(get_agent_store)]


# --------------------------------------------------------------------------- #
# Routes                                                                      #
# --------------------------------------------------------------------------- #


@router.post(
    "/github/repos/{connection_id}/sync",
    response_model=RepoSyncResult,
)
def sync_repo(
    principal: WriterDep,  # first: authorise before the GitHub client is built (501 unconfigured)
    client: GitHubDep,
    session: SessionDep,
    connection_id: uuid.UUID,
) -> RepoSyncResult:
    """Sync a connected repository (full or incremental by last-synced sha).

    The repository is resolved **server-side** from ``connection_id`` scoped to
    the caller's workspace — never from the request body — so a caller cannot
    point the server's privileged token at an arbitrary or another tenant's repo.
    An unknown or foreign connection id is reported as 404.
    """
    try:
        row = find_repository(session, principal.workspace_id, connection_id, active=True)
    except RepositoryNotFound:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="repository connection not found",
        ) from None
    connection = RepositoryConnection(
        id=row.id,
        provider=RepoProvider(row.provider.value),
        full_name=row.name,
        installation_id=row.installation_id,
        default_branch=row.default_branch,
        metadata=row.config or {},
    )
    try:
        return client.sync_repo(connection)
    except GitHubError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/repositories", response_model=RepositoryOut, status_code=status.HTTP_201_CREATED)
def register_repository(
    principal: KeyManagerDep,
    body: RepositoryCreate,
    session: SessionDep,
    service: AuthServiceDep,
    transport: HostTransportDep,
) -> RepositoryOut:
    """Register a repository; its installation and repository ids come from the host."""
    try:
        row = create_repository(
            session, service.vault, principal.workspace_id, body, transport=transport
        )
    except RepositoryRefused as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    except RepositoryExists as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except (GitHubError, httpx.HTTPError):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "the code host lookup failed") from None
    out = RepositoryOut.model_validate(row)
    service.audit.emit(
        action="repository.registered",
        principal=principal,
        target_type="repository_connection",
        target_id=out.id,
        details=out.model_dump(mode="json", include={"provider", "host", "path", "repo_id"}),
    )
    return out


@router.get("/repositories", response_model=list[RepositoryOut])
def get_repositories(principal: ReaderDep, session: SessionDep) -> list[RepositoryOut]:
    return [
        RepositoryOut.model_validate(r) for r in list_repositories(session, principal.workspace_id)
    ]


@router.get("/repositories/{connection_id}", response_model=RepositoryOut)
def get_repository(
    connection_id: uuid.UUID, principal: ReaderDep, session: SessionDep
) -> RepositoryOut:
    try:
        return RepositoryOut.model_validate(
            find_repository(session, principal.workspace_id, connection_id)
        )
    except RepositoryNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "repository connection not found") from None


@router.patch("/repositories/{connection_id}", response_model=RepositoryOut)
def change_repository(
    connection_id: uuid.UUID,
    patch: RepositoryPatch,
    principal: KeyManagerDep,
    session: SessionDep,
    service: AuthServiceDep,
) -> RepositoryOut:
    """Change the default branch, policy profile or active flag."""
    return _update(service, session, principal, connection_id, patch, "repository.updated")


@router.delete("/repositories/{connection_id}", response_model=RepositoryOut)
def remove_repository(
    connection_id: uuid.UUID, principal: KeyManagerDep, session: SessionDep, service: AuthServiceDep
) -> RepositoryOut:
    """Deactivate the connection; runs and links that name it keep their history."""
    patch = RepositoryPatch(is_active=False)
    return _update(service, session, principal, connection_id, patch, "repository.removed")


def _update(
    service: AuthService,
    session: Session,
    principal: Principal,
    connection_id: uuid.UUID,
    patch: RepositoryPatch,
    action: str,
) -> RepositoryOut:
    try:
        row = update_repository(session, principal.workspace_id, connection_id, patch)
    except RepositoryNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{exc} not found") from None
    service.audit.emit(
        action=action,
        principal=principal,
        target_type="repository_connection",
        target_id=connection_id,
        details=patch.model_dump(mode="json", exclude_unset=True),
    )
    return RepositoryOut.model_validate(row)


@router.post(
    "/github/pull-requests",
    response_model=PullRequest,
    status_code=status.HTTP_201_CREATED,
    dependencies=[WriteGate],
)
def open_pr(client: GitHubDep, request: PullRequestRequest) -> PullRequest:
    """Open a pull request (optionally requesting reviewers / labels)."""
    try:
        return client.open_pr(request)
    except GitHubError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


#: GitHub returns both ids as JSON numbers; a whole number is taken as its digits (#600).
_GitHubId = Annotated[str, BeforeValidator(lambda v: str(v) if type(v) is int else v)]


class GitHubAppCredentialsIn(BaseModel):
    """A workspace's GitHub App: the ids are URL path segments, the key never echoes."""

    model_config = ConfigDict(extra="forbid")

    app_id: _GitHubId = Field(pattern=r"^[A-Za-z0-9.]{1,64}$")
    installation_id: _GitHubId | None = Field(default=None, pattern=r"^[0-9]{1,20}$")
    private_key: SecretStr


class GitHubAppCredentialsOut(BaseModel):
    app_id: str
    installation_id: str | None


async def _github_app_body(request: Request) -> GitHubAppCredentialsIn:
    """The body, validated here: FastAPI's own 422 (cached for a day) would echo the key."""
    try:
        return GitHubAppCredentialsIn.model_validate_json(await request.body())
    except ValidationError as exc:
        known = set(GitHubAppCredentialsIn.model_fields)
        fields = sorted({str(e["loc"][0]) for e in exc.errors() if e["loc"]} & known)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"invalid GitHub App credentials {fields}: expected app_id, an optional "
            "installation_id of digits (either id a JSON number or a string) and "
            "private_key, and nothing else",
        ) from None


GitHubAppBody = Annotated[GitHubAppCredentialsIn, Depends(_github_app_body)]


def _github_apps(service: AuthService, workspace_id: uuid.UUID) -> list[uuid.UUID]:
    stored = service.vault.list_secrets(workspace_id)
    return [s.id for s in stored if s.name == WORKSPACE_SECRET_NAME]


def _drop(service: AuthService, workspace_id: uuid.UUID, secret_ids: list[uuid.UUID]) -> None:
    for secret_id in secret_ids:
        with contextlib.suppress(SecretNotFoundError):  # a concurrent call removed it first
            service.vault.delete_secret(workspace_id, secret_id)


@router.put("/github/app-credentials", response_model=GitHubAppCredentialsOut)
def set_github_app_credentials(
    principal: KeyManagerDep, body: GitHubAppBody, service: AuthServiceDep
) -> GitHubAppCredentialsOut:
    """Store the workspace's GitHub App in its vault, replacing any before (#186).

    A repository connection's installation id wins over this one for its runs.
    The private key is never returned.
    """
    key = body.private_key.get_secret_value()
    try:
        build_app_jwt(body.app_id, key)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="private_key is not a usable PEM private key",
        ) from None
    shown = GitHubAppCredentialsOut(app_id=body.app_id, installation_id=body.installation_id)
    existing = _github_apps(service, principal.workspace_id)
    # New first, then only what was there before: a run never finds none, a failed
    # write keeps the old ones, and two concurrent calls never remove each other's.
    service.vault.put_secret(
        workspace_id=principal.workspace_id,
        name=WORKSPACE_SECRET_NAME,
        secret=json.dumps({**shown.model_dump(), "private_key_pem": key}),
        kind=APIKeyKind.INTEGRATION_TOKEN,
        provider="github",
    )
    _drop(service, principal.workspace_id, existing)
    service.audit.redactor.register_known_secret(key)
    service.audit.emit(
        action="github_app.credentials_set",
        principal=principal,
        target_type="workspace",
        target_id=principal.workspace_id,
        details=shown.model_dump(),
    )
    return shown


@router.delete("/github/app-credentials", status_code=status.HTTP_204_NO_CONTENT)
def clear_github_app_credentials(principal: KeyManagerDep, service: AuthServiceDep) -> Response:
    """Remove the workspace's GitHub App: its runs can no longer reach GitHub (#186)."""
    _drop(service, principal.workspace_id, _github_apps(service, principal.workspace_id))
    service.audit.emit(
        action="github_app.credentials_cleared",
        principal=principal,
        target_type="workspace",
        target_id=principal.workspace_id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


#: Where the App a health check probed came from, as its message names it (#599).
_APP_SOURCES = {
    "workspace": "the workspace's GitHub App (PUT /integration/github/app-credentials)",
    "environment": "the SCF_GITHUB_* GitHub App (development only: the workspace has none)",
}


@router.get("/github/health", response_model=HealthResult)
def github_health(
    principal: ReaderDep, service: AuthServiceDep, transport: HostTransportDep
) -> HealthResult:
    """Whether the GitHub App this workspace's runs use answers GitHub (HARD-01 J2, #599).

    That is the App the runs and repository registration use: the workspace's own,
    else, only in development, the ``SCF_GITHUB_*`` one. ``message`` says which it
    probed, or why there is none. The probe signs an App JWT and reads ``GET /app``,
    so a wrong id or key is unhealthy; the key is never echoed. ``READ`` permission.
    """
    try:
        app = workspace_app(service.vault, principal.workspace_id)
    except (SecretNotFoundError, KeyError, TypeError, ValueError, GitHubError):
        return HealthResult(
            healthy=False, status="error", message="the GitHub App credentials are unusable"
        )
    if app is None:
        settings = get_settings()
        unused = " (SCF_GITHUB_APP_ID is set, but only development uses it)"
        return HealthResult(
            healthy=False,
            status="not_configured",
            message=NO_APP + (unused if settings.github_app_id else ""),
        )
    source, app_id, key = app
    where = _APP_SOURCES[source]
    started = datetime.now(UTC)
    try:
        jwt = build_app_jwt(app_id, key)
        with httpx.Client(
            base_url=get_settings().github_api_url, transport=transport, timeout=10.0
        ) as client:
            resp = client.get(
                "/app",
                headers={
                    "Authorization": f"Bearer {jwt}",
                    "Accept": "application/vnd.github+json",
                },
            )
    except Exception:  # a malformed key or no route to GitHub: unhealthy, never echoed
        return HealthResult(healthy=False, status="error", message=f"{where} could not be checked")
    healthy = resp.status_code < 400
    return HealthResult(
        healthy=healthy,
        status="ok" if healthy else "error",
        latency_ms=int((datetime.now(UTC) - started).total_seconds() * 1000),
        message=where if healthy else f"{where}: GitHub answered {resp.status_code}",
        checked_at=datetime.now(UTC),
    )


#: The ``(event, action)`` deliveries that say something about a run's change.
_CHANGE_DELIVERIES = frozenset(
    {
        ("pull_request", "closed"),
        ("pull_request", "reopened"),
        ("pull_request", "synchronize"),
        ("pull_request_review", "submitted"),
    }
)


def _record_pr_feedback(
    factory: sessionmaker[Session],
    event: WebhookEvent,
    client_for: ClientFactory | None = None,
) -> Revision | Integration | None:
    """Write what a run's PR delivery says (spec J §2.5, spec 005 FR-009); else no-op.

    A ``pull_request`` ``closed``/``reopened``/``synchronize`` or
    ``pull_request_review`` ``submitted`` delivery resolves, once, to an agent run
    (recorded repo + PR number, else the head branch). On ``closed``, ``merged`` reinforces every
    fact/memory in the run's ``context_refs`` and an unmerged close weakens
    them, idempotent per ``(run_id, fact_id)``. Every such delivery then records
    the change outcome, a revert or an intervention (``change_outcomes``),
    idempotent under redelivery. A PR that maps to no run is ignored.

    A review that requests changes returns the revision to send the run back to
    work with, when ``client_for`` can confirm the reviewer may write (#387). A
    merged governed run's pull request returns the integration to tell it of (#614).
    """
    event_type = (event.event_type or "").lower()
    payload: dict[str, Any] = event.payload or {}
    if (event_type, payload.get("action")) not in _CHANGE_DELIVERIES:
        return None
    pull_request = payload.get("pull_request")
    if not isinstance(pull_request, dict):
        return None
    raw_number = pull_request.get("number", payload.get("number"))
    is_int = isinstance(raw_number, int) and not isinstance(raw_number, bool)
    number = raw_number if is_int else None
    if number is None and isinstance(raw_number, str) and raw_number.isdigit():
        number = int(raw_number)
    repository = payload.get("repository")
    repo_full_name = repository.get("full_name") if isinstance(repository, dict) else None
    head = pull_request.get("head")
    head_ref = head.get("ref") if isinstance(head, dict) else None
    # A fork PR (head repository differs from the base repository) can
    # never be an SCF run branch, so its head ref must not reach the
    # branch-name fallback — anyone can name a fork branch after a run.
    head_repo = head.get("repo") if isinstance(head, dict) else None
    head_repo_name = head_repo.get("full_name") if isinstance(head_repo, dict) else None
    base = pull_request.get("base")
    base_repo = base.get("repo") if isinstance(base, dict) else None
    base_repo_name = base_repo.get("full_name") if isinstance(base_repo, dict) else None
    base_name = base_repo_name if isinstance(base_repo_name, str) else repo_full_name
    effective_head_ref = head_ref if isinstance(head_ref, str) else None
    if (
        isinstance(head_repo_name, str)
        and isinstance(base_name, str)
        and head_repo_name != base_name
    ):
        effective_head_ref = None
    repo = repo_full_name if isinstance(repo_full_name, str) else None
    with factory() as session:
        run = resolve_run_for_pull_request(
            session, repo_full_name=repo, number=number, head_ref=effective_head_ref
        )
        if payload.get("action") == "closed":
            record_pull_request_outcome(session, run=run, merged=pull_request.get("merged") is True)
            integration = integration_for_delivery(
                session, run=run, pull_request=pull_request, repo_full_name=repo, number=number
            )
        record_change_event(
            session,
            run=run,
            event_type=event_type,
            payload=payload,
            repo_full_name=repo,
            number=number,
        )
        if payload.get("action") == "closed":
            return integration
        review = payload.get("review")
        if (
            client_for is None
            or event_type != "pull_request_review"
            or not isinstance(review, dict)
            or str(review.get("state") or "").lower() != "changes_requested"
        ):
            return None
        if run is None or repo is None or number is None:
            logger.info("a review requesting changes was ignored: no_run")
            return None
        return revision_for_review(
            session,
            run=run,
            review=review,
            repo_full_name=repo,
            number=number,
            client_for=client_for,
        )


def _webhook_event(body: bytes, github_event: str | None) -> WebhookEvent:
    """SCF's own envelope, or a GitHub App delivery wrapped into one.

    GitHub sends the raw event JSON and names the event in ``X-GitHub-Event``;
    without this, every real delivery to the configured App webhook URL was a 422.
    """
    if github_event:
        try:
            raw = json.loads(body)
        except ValueError:
            raw = None
        if isinstance(raw, dict) and not {"source", "event_type"} <= raw.keys():
            return WebhookEvent(source="github", event_type=github_event, payload=raw)
    return WebhookEvent.model_validate_json(body)


@router.post("/github/webhooks", response_model=CIStatus)
async def github_webhook(
    request: Request,
    secret: WebhookSecretDep,
    feedback_factory: FeedbackFactoryDep,
    client_for: ReviewClientDep,
    engine_for: ReviewEngineDep,
    x_hub_signature_256: Annotated[str | None, Header()] = None,
    x_github_event: Annotated[str | None, Header()] = None,
) -> CIStatus:
    """Ingest a GitHub webhook and return the parsed CI status (offline; pure).

    This route is intentionally outside the principal dependency so provider
    callbacks reach it, which makes the HMAC signature the *only* trust boundary.
    The raw body is verified against the configured webhook secret
    (``X-Hub-Signature-256``) before it is parsed; a missing/invalid signature —
    or an unconfigured secret — is rejected (fail-closed), so forged CI/status
    events cannot drive workflow transitions.
    """
    body = await request.body()
    if not secret or not verify_github_signature(secret, body, x_hub_signature_256):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid or missing webhook signature",
        )
    try:
        event = _webhook_event(body, x_github_event)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="invalid webhook payload",
        ) from exc
    # Signature-verified by here, which covers every workspace's use of the App.
    if (event.event_type or "").lower() == "push":
        repository = event.payload.get("repository")
        sync_pushed_sources(
            feedback_factory,
            DbRepoProvider.GITHUB,
            repository_url=repository.get("html_url") if isinstance(repository, dict) else None,
            ref=event.payload.get("ref"),
            after=event.payload.get("after"),
        )
    # A closed PR writes outcome feedback for the facts its run consumed
    # (spec J §2.5). Every other event keeps the long-standing pure
    # CI-parsing behaviour and response.
    feedback = _record_pr_feedback(feedback_factory, event, client_for)
    if isinstance(feedback, Integration):
        await _complete_run(engine_for, feedback)
    elif feedback is not None:
        await _send_back_to_work(feedback_factory, engine_for, feedback)
    return parse_github_webhook(event)


async def _complete_run(engine_for: EngineFactory, done: Integration) -> None:
    """Tell the run's workflow its change is integrated: it waits for no one then (#614)."""
    try:
        with engine_for(done.workspace_id) as engine:
            if hasattr(engine, "achange_integrated"):  # only the durable engine's runs wait
                await engine.achange_integrated(done.workflow_run_id, done.change)
    except Exception:  # the delivery is recorded all the same
        logger.exception("run %s was not told its change is integrated", done.workflow_run_id)


async def _send_back_to_work(
    factory: sessionmaker[Session], engine_for: EngineFactory, revision: Revision
) -> None:
    """Submit ``changes_requested`` to the run's workflow, and audit the outcome (#387)."""
    reason: str | None = None
    try:
        with engine_for(revision.workspace_id) as engine:
            await engine.atransition(
                revision.workflow_run_id,
                EVENT_CHANGES_REQUESTED,
                actor=f"github:{revision.reviewer}",
                **revision.payload,
            )
    except Exception:  # the run is not at its pr gate: nothing to send back
        reason = "not_awaiting_review"
    with factory() as session:
        run = session.scalar(
            select(AgentRun).where(AgentRun.workflow_run_id == revision.workflow_run_id).limit(1)
        )
        if run is not None:
            record_revision(
                session, run=run, review_id=revision.payload["review_id"], reason=reason
            )


@router.post(
    "/slack/notify",
    response_model=SlackDeliveryResult,
    dependencies=[WriteGate],
)
def slack_notify(notifier: SlackDep, message: SlackMessage) -> SlackDeliveryResult:
    """Send a Slack notification."""
    try:
        return notifier.notify(message)
    except SlackError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


def _digest_out(row: SlackDigestSetting) -> DigestSettingOut:
    return DigestSettingOut(
        workspace_id=row.workspace_id,
        enabled=row.enabled,
        channel=row.channel,
        local_time=row.local_time,
        timezone=row.timezone,
    )


@router.get(
    "/slack/digest", response_model=DigestSettingOut, summary="The daily Slack digest setting."
)
def get_slack_digest(principal: ReaderDep, session: DbSession) -> DigestSettingOut:
    """404 until a workspace admin has set it."""
    row = session.scalar(
        select(SlackDigestSetting).where(SlackDigestSetting.workspace_id == principal.workspace_id)
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no digest is set")
    return _digest_out(row)


@router.put("/slack/digest", response_model=DigestSettingOut, summary="Set the daily Slack digest.")
def put_slack_digest(
    principal: AdminDep, session: DbSession, body: DigestSettingIn
) -> DigestSettingOut:
    """Turn the digest on or off and set its channel, local time and time zone (admin)."""
    row = session.scalar(
        select(SlackDigestSetting).where(SlackDigestSetting.workspace_id == principal.workspace_id)
    )
    if row is None:
        row = SlackDigestSetting(workspace_id=principal.workspace_id, **body.model_dump())
        session.add(row)
    else:
        for name, value in body.model_dump().items():
            setattr(row, name, value)
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action="integration.slack_digest.updated",
            actor_id=principal.user_id,
            target_type="slack_digest_setting",
            details=body.model_dump(),
        )
    )
    session.commit()
    return _digest_out(row)


def _paging_out(row: PagingSetting) -> PagingSettingOut:
    return PagingSettingOut(workspace_id=row.workspace_id, enabled=row.enabled, channel=row.channel)


@router.get("/slack/paging", response_model=PagingSettingOut, summary="Where pages go.")
def get_slack_paging(principal: ReaderDep, session: DbSession) -> PagingSettingOut:
    """404 until a workspace admin has set it: until then nothing is paged."""
    row = session.scalar(
        select(PagingSetting).where(PagingSetting.workspace_id == principal.workspace_id)
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no paging is set")
    return _paging_out(row)


@router.put("/slack/paging", response_model=PagingSettingOut, summary="Set where pages go.")
def put_slack_paging(
    principal: AdminDep, session: DbSession, body: PagingSettingIn
) -> PagingSettingOut:
    """Turn paging on or off and set its channel (admin)."""
    row = session.scalar(
        select(PagingSetting).where(PagingSetting.workspace_id == principal.workspace_id)
    )
    if row is None:
        row = PagingSetting(workspace_id=principal.workspace_id, **body.model_dump())
        session.add(row)
    else:
        row.enabled, row.channel = body.enabled, body.channel
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action="integration.slack_paging.updated",
            actor_id=principal.user_id,
            target_type="paging_setting",
            details=body.model_dump(),
        )
    )
    session.commit()
    return _paging_out(row)


@router.post(
    "/slack/approvals/{approval_id}/notify",
    response_model=SlackDeliveryResult,
)
def slack_notify_approval(
    notifier: SlackDep,
    store: ApprovalStoreDep,
    refs: SlackRefStoreDep,
    principal: WriterDep,
    approval_id: uuid.UUID,
) -> SlackDeliveryResult:
    """Post the Block Kit approval message for an existing gate (WRITE-gated).

    The gate is resolved **server-side** from ``approval_id`` scoped to the
    caller's workspace (never a caller-supplied body), so a caller cannot notify
    on another tenant's gate. On a successful post the resolved channel + message
    ``ts`` are stashed so the interactivity handler can edit the message in place.
    """
    request = store.get(approval_id, workspace_id=principal.workspace_id)
    if request is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no approval request {approval_id}",
        )
    try:
        result = notifier.notify_approval(request)
    except SlackError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    if result.ok and result.channel and result.ts:
        refs.record(approval_id, channel=result.channel, ts=result.ts)
    return result


# --------------------------------------------------------------------------- #
# Inbound Slack (signature-verified untrusted intake — NO principal dep)       #
#                                                                             #
# Mirrors the GitHub-webhook + F17 alert-webhook pattern: the raw body is read #
# before any parsing, the Slack v0 signature is the ONLY trust boundary, and   #
# the routes fail closed — 501 when the signing secret is unconfigured, 401 on #
# a missing/forged/stale signature — with no state change on rejection.        #
# --------------------------------------------------------------------------- #

# action_id/value verb -> the decision it records.
_SLACK_ACTION_STATUS: dict[str, ApprovalStatus] = {
    "approve": ApprovalStatus.APPROVED,
    "reject": ApprovalStatus.REJECTED,
    "request_changes": ApprovalStatus.CHANGES_REQUESTED,
}
_SLACK_ACTION_LABEL: dict[str, str] = {
    "approve": "Approved",
    "reject": "Rejected",
    "request_changes": "Changes requested",
}


def _verify_slack_request(
    secret: str | None,
    settings: Settings,
    body: bytes,
    timestamp: str | None,
    signature: str | None,
) -> None:
    """Fail closed on an unconfigured secret (501) or a bad signature (401)."""
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="Slack signing secret not configured",
        )
    if not verify_slack_signature(
        secret,
        timestamp or "",
        body,
        signature,
        max_skew_seconds=settings.slack_signature_max_skew_seconds,
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid or missing Slack signature",
        )


def _slack_actor(payload: dict[str, object]) -> str:
    """Map a Slack ``user`` block onto a stable, human-readable decider identity."""
    user = payload.get("user")
    if isinstance(user, dict):
        for key in ("username", "name", "id"):
            value = user.get(key)
            if value:
                return f"slack:{value}"
    return "slack:unknown"


def _run_status_body(store: AgentRunStore, raw_run_id: str) -> str:
    """Resolve ``/forge status <run>`` against the live agent-run store.

    Mirrors the interactivity handler's ``owner_of`` pattern: the slash command is
    unauthenticated untrusted intake (no SCF principal), so the owning workspace
    is resolved from the run id and the run is then read back through the normal
    workspace-scoped :meth:`AgentRunStore.get`. A malformed or unknown id yields
    the not-found copy (never fabricated). The response reports the run's real
    :class:`~scf_contracts.enums.RunStatus`, plus the number of recorded steps
    when the run carries any (the only step/phase detail the run model holds).
    """
    try:
        run_id = uuid.UUID(raw_run_id)
    except ValueError:
        return f"*SCF* — no run `{raw_run_id}` found."
    owner = store.owner_of(run_id)
    result = store.get(run_id, workspace_id=owner) if owner is not None else None
    if result is None:
        return f"*SCF* — no run `{raw_run_id}` found."
    detail = ""
    if result.steps:
        count = len(result.steps)
        detail = f" ({count} step{'s' if count != 1 else ''})"
    return f"run {run_id}: {result.status.value}{detail}"


def _command_blocks(text: str, store: AgentRunStore) -> dict[str, object]:
    """Build the ephemeral Block Kit response for a ``/forge`` sub-command."""
    parts = text.strip().split()
    sub = parts[0].lower() if parts else "help"
    if sub == "status" and len(parts) > 1:
        body = _run_status_body(store, parts[1])
    else:
        body = (
            "*SCF* commands:\n"
            "• `/forge help` — show this help\n"
            "• `/forge status <run-id>` — live run status"
        )
    return {
        "response_type": "ephemeral",
        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": body}}],
    }


@router.post("/slack/commands")
async def slack_slash_command(
    request: Request,
    secret: SlackSigningSecretDep,
    settings: SettingsDep,
    store: AgentRunStoreDep,
    x_slack_signature: Annotated[str | None, Header()] = None,
    x_slack_request_timestamp: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """Handle a signed ``/forge`` slash command (``x-www-form-urlencoded``).

    Verifies the Slack v0 signature over the raw body, then returns an ephemeral
    Block Kit response within Slack's 3-second budget. ``/forge status <run>`` is
    resolved live against the shared :class:`~scf_api.routers.agent.AgentRunStore`
    (the same store the runs API serves ``GET /agent/runs/{id}`` from). Fail-closed:
    501 when no signing secret is configured, 401 on a bad/missing/stale signature.
    """
    body = await request.body()
    _verify_slack_request(secret, settings, body, x_slack_request_timestamp, x_slack_signature)
    form = parse_qs(body.decode("utf-8", errors="replace"))
    text = (form.get("text") or [""])[0]
    return JSONResponse(content=_command_blocks(text, store))


@router.post("/slack/interactions")
async def slack_interaction(
    request: Request,
    secret: SlackSigningSecretDep,
    settings: SettingsDep,
    store: ApprovalStoreDep,
    refs: SlackRefStoreDep,
    notifier: SlackDep,
    audit: AuditLogDep,
    x_slack_signature: Annotated[str | None, Header()] = None,
    x_slack_request_timestamp: Annotated[str | None, Header()] = None,
) -> JSONResponse:
    """Handle a signed Block Kit ``block_actions`` payload → an approval decision.

    Verifies the Slack v0 signature over the raw body, resolves the embedded
    ``{verb}:{approval_id}`` action, maps the Slack actor to a decider identity,
    and round-trips the decision through the workspace-scoped
    :class:`ApprovalStore`. An unknown/foreign approval id is a **no-op** (still
    200 so Slack does not retry) and is audited. Best-effort ``chat.update``
    renders the outcome on the original message. Never leaks a secret/signature.
    """
    body = await request.body()
    _verify_slack_request(secret, settings, body, x_slack_request_timestamp, x_slack_signature)

    form = parse_qs(body.decode("utf-8", errors="replace"))
    raw_payload = (form.get("payload") or [""])[0]
    try:
        payload = parse_slack_interaction(raw_payload)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="invalid Slack interaction payload",
        ) from exc

    actions = payload.get("actions")
    action = actions[0] if isinstance(actions, list) and actions else {}
    value = action.get("value") if isinstance(action, dict) else None
    verb, _, ref = (value or "").partition(":")

    try:
        approval_id = uuid.UUID(ref)
    except ValueError:
        approval_id = None

    if verb not in _SLACK_ACTION_STATUS or approval_id is None:
        audit.record(
            category=AuditCategory.INTEGRATION,
            action="slack.interaction.ignored",
            target=redact_text(ref) if ref else None,
            status="ignored",
            detail="unrecognised Slack action",
        )
        return JSONResponse(content={"ok": True})

    actor = _slack_actor(payload)
    owner = store.owner_of(approval_id)
    if owner is None:
        # Unknown or cross-tenant id: no state change, still 200 (AC6).
        audit.record(
            category=AuditCategory.INTEGRATION,
            action="slack.interaction.noop",
            target=str(approval_id),
            actor=actor,
            status="skipped",
            detail="unknown or cross-tenant approval id",
        )
        return JSONResponse(content={"ok": True})

    decided = store.decide(
        approval_id,
        workspace_id=owner,
        status=_SLACK_ACTION_STATUS[verb],
        decided_by=actor,
        reason=None,
    )
    audit.record(
        category=AuditCategory.INTEGRATION,
        action="slack.interaction.decide",
        target=str(approval_id),
        actor=actor,
        status="ok",
        metadata={"decision": _SLACK_ACTION_STATUS[verb].value},
    )

    # Best-effort in-place update of the original approval message (AC9). The
    # notifier never raises; guard anyway so an update failure never 500s Slack.
    ref_target = refs.get(approval_id)
    if decided is not None and ref_target is not None:
        channel, ts = ref_target
        label = _SLACK_ACTION_LABEL[verb]
        text = f"{label} by {actor}"
        with contextlib.suppress(SlackError):
            notifier.update_message(
                channel=channel,
                ts=ts,
                text=text,
                blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": text}}],
            )

    return JSONResponse(content={"ok": True})


__all__ = [
    "ApprovalStore",
    "SlackApprovalRefStore",
    "get_approval_store",
    "get_github_client",
    "get_github_client_optional",
    "get_github_webhook_secret",
    "get_integration_audit_log",
    "get_repository_host_transport",
    "get_slack_notifier",
    "get_slack_ref_store",
    "get_slack_signing_secret",
    "router",
]
