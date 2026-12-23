"""Persistence + orchestration for the PM-adapter router (F18).

Owns ``pm_connection`` / ``pm_task_link`` / ``pm_webhook_delivery`` rows, stores
provider secrets in the F37 vault (never in a column/response), builds adapters
through an injectable transport factory (so tests stay socket-free), verifies +
dedupes inbound webhooks, and writes an immutable audit entry per accepted
webhook / health probe.

Board-write execution now runs: each accepted (non-skipped) delivery enqueues
the worker task ``scf.pm.process_webhook``
(``scf_worker.tasks.pm_sync``), which re-fetches the changed issue through
the provider adapter and upserts the board via the F01 Postgres board
substrate (``SqlAlchemyBoardService`` + ``DbLinkRepository``), workspace-
scoped and idempotent on redelivery. Enqueueing is fail-open: a broker outage
logs a loud warning and the webhook still returns 202 (the persisted delivery
row is the durable record for reprocessing).

A delivery whose enqueue failed stays ``received`` with its parsed hint on the
row; the worker's reprocess sweep re-enqueues it, and the worker's poll keeps
boards whose webhooks go quiet in step (#380).

Still parked (unchanged scope): OAuth code exchange, historical backfill,
manual conflict-resolve execution, external delete propagation, and the
outbound ``activity_events`` scan.
"""

from __future__ import annotations

import builtins
import contextlib
import hashlib
import importlib
import logging
import secrets
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.vault import SecretNotFoundError, SecretVault
from scf_api.enqueue import celery_app
from scf_api.observability.audit import AuditCategory, AuditLog
from scf_api.schemas.pm import LABEL_TRIGGER_PROVIDERS, PMDispatchConfig, check_sender_ids
from scf_api.services.board_transport import board_transport, check_board_address
from scf_api.services.pushed_sync import sync_pushed_sources
from scf_api.settings import get_settings
from scf_contracts.enums import APIKeyKind
from scf_contracts.pm import (
    AdapterContext,
    GenericAdapterConfig,
    HealthResult,
    PMAdapter,
    PMConnectionConfig,
    WebhookEvent,
)
from scf_contracts.pm import PMProvider as ContractsProvider
from scf_db.base import in_workspace
from scf_db.models import Project
from scf_db.models.enums import (
    PMAuthType,
    PMConflictPolicy,
    PMConnectionStatus,
    PMDeliveryStatus,
    PMProvider,
    PMSyncDirection,
    PMSyncState,
    RepoProvider,
)
from scf_db.models.pm import (
    QUEUE_PICK_ORDER,
    PMConnection,
    PMDispatchPause,
    PMDispatchQueueEntry,
    PMTaskLink,
    PMWebhookDelivery,
)
from scf_integrations.pm import PMError, build_adapter
from scf_integrations.pm.auth import token_header
from scf_integrations.pm.jira import auth as jira_auth
from scf_integrations.pm.transport import (
    HttpxJiraTransport,
    HttpxLinearTransport,
    HttpxPMTransport,
    PMTransport,
)

logger = logging.getLogger(__name__)

#: Must match ``apps/worker/scf_worker/tasks/pm_sync.py::PM_SYNC_TASK`` —
#: duplicated (not imported) because ``forge-api`` cannot depend on
#: ``forge-worker`` (the dependency runs the other way); mirrors the
#: ``FULL_SYNC_TASK`` pattern in ``mcp_index_service.py``.
PROCESS_WEBHOOK_TASK = "scf.pm.process_webhook"
#: The worker task that starts a workspace's queued issues after a resume (#393).
RESUME_DISPATCH_TASK = "scf.pm.resume_dispatch"

#: A connection with no webhook for this long is degraded unless its config
#: sets ``webhook_window_minutes`` (#380).
DEFAULT_WEBHOOK_WINDOW_MINUTES = 24 * 60

#: These ask a new webhook's address to prove itself, and SCF answers only while an
#: administrator is setting one up (#1083).
HANDSHAKE_PROVIDERS = frozenset({PMProvider.ASANA, PMProvider.MONDAY})
WEBHOOK_SETUP_MINUTES = 15
#: These sign with a secret of their own, which an administrator enters here.
ENTERED_SECRET_PROVIDERS = frozenset(
    {PMProvider.CLICKUP, PMProvider.LINEAR, PMProvider.TRELLO, PMProvider.MONDAY}
)


_celery_app = celery_app  # the seam tests monkeypatch


def enqueue_process_webhook(
    delivery_row_id: uuid.UUID, payload: dict | None = None
) -> None:  # pragma: no cover - prod seam
    """Enqueue the worker board-write task for one persisted delivery.

    ``payload`` is the adapter's parsed, secret-free webhook hint subset (spec
    M M3 needs the label / sender / repository / echo-marker hints, which are
    not columns on the delivery row). Omitted for providers that do not need
    it, so already-queued messages without the kwarg stay consumable.
    """
    kwargs = {"payload": payload} if payload is not None else {}
    _celery_app().send_task(PROCESS_WEBHOOK_TASK, args=[str(delivery_row_id)], kwargs=kwargs)


def enqueue_resume_dispatch(workspace_id: uuid.UUID) -> None:  # pragma: no cover - prod seam
    _celery_app().send_task(RESUME_DISPATCH_TASK, args=[str(workspace_id)])


class PMConnectionNotFound(LookupError):
    """Raised when a connection id is absent in the caller's workspace."""


class PMConflictExists(ValueError):
    """Raised when the board (provider + external project key) is already connected."""


class PMAddressRefused(ValueError):
    """Raised for an address that a board can't be connected at."""


class PMConfigRefused(ValueError):
    """Raised for a connection setting that is missing or doesn't fit its provider."""


class PMConnectionAmbiguous(LookupError):
    """Raised when a project holds several connections of the provider asked for."""


def _default_transport_factory(connection: PMConnection) -> PMTransport:
    if connection.provider == PMProvider.JIRA:
        base = (
            jira_auth.cloud_api_base(connection.jira_cloud_id or "")
            if (connection.jira_cloud_id)
            else (connection.external_base_url or "")
        )
        return HttpxJiraTransport(transport=board_transport(), base_url=base)
    if connection.provider == PMProvider.LINEAR:
        return HttpxLinearTransport(transport=board_transport())
    # Every other client sends absolute URLs (its API host or the connection's base URL).
    return HttpxPMTransport(transport=board_transport())


def _now() -> datetime:
    return datetime.now(UTC)


def webhook_url(connection: PMConnection) -> str:
    """Where ``connection``'s provider sends events: SCF's configured public address."""
    base = get_settings().public_url.rstrip("/")
    return f"{base}/integrations/pm/webhooks/{connection.provider.value}/{connection.id}"


def _checked_generic_config(
    provider: PMProvider, config: GenericAdapterConfig | None
) -> GenericAdapterConfig | None:
    if (provider == PMProvider.GENERIC) != (config is not None):
        raise PMConfigRefused("generic_config belongs to the provider generic, which needs it")
    if config is not None:
        try:
            check_board_address(config.base_url, get_settings())
        except ValueError as exc:
            raise PMConfigRefused(f"generic_config.base_url: {exc}") from exc
    return config


class PMConnectionService:
    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        vault: SecretVault,
        audit: AuditLog,
        transport_factory: Callable[[PMConnection], PMTransport] = _default_transport_factory,
        process_webhook_enqueue: Callable[[uuid.UUID, dict | None], None] = (
            enqueue_process_webhook
        ),
        resume_dispatch_enqueue: Callable[[uuid.UUID], None] = enqueue_resume_dispatch,
    ) -> None:
        self._sf = session_factory
        self._vault = vault
        self._audit = audit
        self._transport_factory = transport_factory
        self._enqueue_process_webhook = process_webhook_enqueue
        self._enqueue_resume_dispatch = resume_dispatch_enqueue

    # ------------------------------------------------------------------ #
    # connection CRUD                                                     #
    # ------------------------------------------------------------------ #

    def create(self, workspace_id: uuid.UUID, cfg: PMConnectionConfig) -> PMConnection:
        provider = PMProvider(cfg.provider.value)
        # Spec M M3: validated by the API schema model before anything is
        # stored; a bad dispatch dict or sender id raises (the router maps 422).
        dispatch = PMDispatchConfig.model_validate(cfg.dispatch or {})
        check_sender_ids(provider, dispatch)
        if cfg.external_base_url:
            try:
                check_board_address(cfg.external_base_url, get_settings())
            except ValueError as exc:
                raise PMAddressRefused(str(exc)) from exc
        generic_config = _checked_generic_config(provider, cfg.generic_config)
        if provider == PMProvider.TRELLO and cfg.auth_type == "api_token" and not cfg.api_key:
            raise PMConfigRefused("Trello needs the API key (api_key) that the token belongs to")
        with self._sf() as session:
            if in_workspace(session, Project, cfg.project_id, workspace_id) is None:
                raise PMConnectionNotFound(f"no project {cfg.project_id}")
            existing = session.execute(
                select(PMConnection.id).where(
                    PMConnection.workspace_id == workspace_id,
                    PMConnection.provider == provider,
                    PMConnection.external_project_key == cfg.external_project_key,
                )
            ).first()
            if existing is not None:
                raise PMConflictExists(
                    f"{provider.value} board {cfg.external_project_key!r} is already connected"
                )

            credential_ref = None
            account_label = None
            if cfg.api_token:
                info = self._vault.put_secret(
                    workspace_id=workspace_id,
                    name=f"pm:{cfg.provider.value}:{cfg.external_project_key}",
                    secret=cfg.api_token,
                    kind=APIKeyKind.INTEGRATION_TOKEN,
                    provider=cfg.provider.value,
                )
                credential_ref = str(info.id)
                account_label = cfg.api_token_email

            # Per-connection webhook signing secret -> vault.
            webhook_secret_ref, _ = self._put_webhook_secret(
                workspace_id, provider, cfg.external_project_key
            )

            config: dict = {}
            if cfg.api_token_email:
                config["api_token_email"] = cfg.api_token_email
            if cfg.api_key:
                config["api_key"] = cfg.api_key
            if generic_config is not None:
                config["generic_config"] = generic_config.model_dump(mode="json")
            config["on_external_delete"] = cfg.on_external_delete
            config["dispatch"] = dispatch.model_dump(mode="json")

            default_status, default_priority = _default_maps(provider)
            connection = PMConnection(
                workspace_id=workspace_id,
                provider=provider,
                name=cfg.name,
                project_id=cfg.project_id,
                external_base_url=cfg.external_base_url,
                external_project_key=cfg.external_project_key,
                external_project_id=cfg.external_project_key,  # resolved live post-merge
                auth_type=PMAuthType(cfg.auth_type),
                credential_ref=credential_ref,
                account_label=account_label,
                granted_scopes=[],
                sync_direction=PMSyncDirection(cfg.sync_direction.value),
                conflict_policy=PMConflictPolicy(cfg.conflict_policy.value),
                status_map=cfg.status_map or default_status,
                priority_map=cfg.priority_map or default_priority,
                field_map=cfg.field_map,
                webhook_secret_ref=webhook_secret_ref,
                status=PMConnectionStatus.PENDING,
                config=config,
            )
            session.add(connection)
            session.flush()
            connection.config = {**config, "webhook_callback_url": webhook_url(connection)}
            session.commit()
            session.refresh(connection)
            session.expunge(connection)
            return connection

    def list(self, workspace_id: uuid.UUID) -> list[PMConnection]:
        with self._sf() as session:
            rows = (
                session.execute(
                    select(PMConnection)
                    .where(PMConnection.workspace_id == workspace_id)
                    .order_by(PMConnection.created_at)
                )
                .scalars()
                .all()
            )
            for r in rows:
                session.expunge(r)
            return list(rows)

    def get_adapter_for_project(
        self, workspace_id: uuid.UUID, project_id: uuid.UUID, provider: str
    ) -> PMAdapter:
        """Resolve the connected adapter for ``provider`` scoped to one project.

        Bridges the F40 ``CREATE_EXTERNAL_ISSUE`` automation action (see
        ``scf_worker.tasks.automations`` / ``automation_actions.py``) to the
        already-connected adapter for the rule's project, never leaking
        connections across workspaces or projects. A project with several
        boards of ``provider`` is refused rather than guessed: a caller that
        holds a connection uses :meth:`adapter_for` instead.
        """
        matches = [
            conn
            for conn in self.list(workspace_id)
            if conn.project_id == project_id and conn.provider.value == provider
        ]
        if len(matches) > 1:
            raise PMConnectionAmbiguous(
                f"project {project_id} has {len(matches)} {provider!r} connections; "
                "name the connection to use"
            )
        if not matches:
            raise PMConnectionNotFound(
                f"no PM connection for provider {provider!r} in project {project_id}"
            )
        return self._build_adapter(matches[0])

    def adapter_for(self, connection: PMConnection) -> PMAdapter:
        """Build the adapter for a connection the caller already holds."""
        return self._build_adapter(connection)

    def key_is_missing(self, connection: PMConnection) -> bool:
        """Whether ``connection`` has a key that can't be read, so it would ask without one."""
        return bool(connection.credential_ref) and self._auth_header(connection) is None

    def get(self, workspace_id: uuid.UUID, connection_id: uuid.UUID) -> PMConnection:
        with self._sf() as session:
            conn = self._load(session, workspace_id, connection_id)
            session.expunge(conn)
            return conn

    def last_webhook_at(self, connection_id: uuid.UUID) -> datetime | None:
        """When the connection's latest webhook arrived (any outcome), if ever."""
        with self._sf() as session:
            return session.scalar(
                select(func.max(PMWebhookDelivery.received_at)).where(
                    PMWebhookDelivery.connection_id == connection_id
                )
            )

    @staticmethod
    def webhook_degraded(
        connection: PMConnection, last_webhook_at: datetime | None, *, now: datetime | None = None
    ) -> bool:
        """No webhook within the connection's window while it should receive them.

        A connection that never received one is measured from its creation.
        """
        if (
            connection.status == PMConnectionStatus.DISABLED
            or connection.sync_direction == PMSyncDirection.OUTBOUND_ONLY
        ):
            return False
        minutes = int(
            (connection.config or {}).get("webhook_window_minutes")
            or DEFAULT_WEBHOOK_WINDOW_MINUTES
        )
        since = last_webhook_at or connection.created_at
        if since.tzinfo is None:  # SQLite reads timestamps back naive
            since = since.replace(tzinfo=UTC)
        return (now or _now()) - since > timedelta(minutes=minutes)

    def link_counts(self, connection_id: uuid.UUID) -> dict[str, int]:
        with self._sf() as session:
            links = (
                session.execute(select(PMTaskLink).where(PMTaskLink.connection_id == connection_id))
                .scalars()
                .all()
            )
        counts: dict[str, int] = {}
        for link in links:
            counts[link.sync_state.value] = counts.get(link.sync_state.value, 0) + 1
        return counts

    def patch(
        self,
        workspace_id: uuid.UUID,
        connection_id: uuid.UUID,
        *,
        name: str | None = None,
        status_map: dict | None = None,
        priority_map: dict | None = None,
        field_map: dict | None = None,
        sync_direction: PMSyncDirection | None = None,
        conflict_policy: PMConflictPolicy | None = None,
        dispatch: PMDispatchConfig | None = None,
        enabled: bool | None = None,
        webhook_window_minutes: int | None = None,
        generic_config: GenericAdapterConfig | None = None,
    ) -> PMConnection:
        with self._sf() as session:
            # Locked: a stale config written back would open a webhook set-up that has ended.
            conn = self._load(session, workspace_id, connection_id, lock=True)
            if generic_config is not None:
                checked = _checked_generic_config(conn.provider, generic_config)
                assert checked is not None
                conn.config = {
                    **(conn.config or {}),
                    "generic_config": checked.model_dump(mode="json"),
                }
            if name is not None:
                conn.name = name
            if status_map is not None:
                conn.status_map = status_map
            if priority_map is not None:
                conn.priority_map = priority_map
            if field_map is not None:
                conn.field_map = field_map
            if sync_direction is not None:
                conn.sync_direction = sync_direction
            if conflict_policy is not None:
                conn.conflict_policy = conflict_policy
            if dispatch is not None:
                check_sender_ids(conn.provider, dispatch)
                conn.config = {**(conn.config or {}), "dispatch": dispatch.model_dump(mode="json")}
            if webhook_window_minutes is not None:
                conn.config = {
                    **(conn.config or {}),
                    "webhook_window_minutes": webhook_window_minutes,
                }
            if enabled is not None:
                conn.status = (
                    PMConnectionStatus.CONNECTED if enabled else PMConnectionStatus.DISABLED
                )
            session.commit()
            session.refresh(conn)
            session.expunge(conn)
            return conn

    def replace_webhook_secret(
        self, workspace_id: uuid.UUID, connection_id: uuid.UUID, entered: str | None = None
    ) -> tuple[PMConnection, str]:
        """Give the connection a new webhook secret; the old one stops working at once (#1075).

        SCF makes it, unless it is ``entered``: the one the provider made (#1083). Also for a
        connection whose stored secret is gone.
        """
        with self._sf() as session:
            conn = self._load(session, workspace_id, connection_id, lock=True)
            if entered is not None:
                if conn.provider not in ENTERED_SECRET_PROVIDERS:
                    raise PMConfigRefused(f"{conn.provider.value} takes the secret that SCF makes")
                entered = entered.strip()
                if not entered:
                    raise PMConfigRefused("the webhook secret is empty")
            old_ref = conn.webhook_secret_ref
            conn.webhook_secret_ref, secret = self._put_webhook_secret(
                workspace_id, conn.provider, conn.external_project_key, entered
            )
            # The address too: the person now sets the webhook up at the one SCF shows.
            conn.config = {**(conn.config or {}), "webhook_callback_url": webhook_url(conn)}
            session.commit()
            session.refresh(conn)
            session.expunge(conn)
        self._forget_secret(workspace_id, old_ref)
        return conn, secret

    def start_webhook_setup(
        self, workspace_id: uuid.UUID, connection_id: uuid.UUID
    ) -> PMConnection:
        """Let the provider's next request prove the webhook's address, once, for a while.

        Asana makes a secret for each webhook, so the one of the webhook before is dropped here.
        """
        with self._sf() as session:
            conn = self._load(session, workspace_id, connection_id, lock=True)
            if conn.provider not in HANDSHAKE_PROVIDERS:
                raise PMConfigRefused(f"{conn.provider.value} has no webhook set-up to wait for")
            old_ref = None
            if conn.provider == PMProvider.ASANA:
                old_ref, conn.webhook_secret_ref = conn.webhook_secret_ref, None
            until = _now() + timedelta(minutes=WEBHOOK_SETUP_MINUTES)
            conn.config = {
                **(conn.config or {}),
                "webhook_callback_url": webhook_url(conn),
                "webhook_setup_until": until.isoformat(),
            }
            session.commit()
            session.refresh(conn)
            session.expunge(conn)
        self._forget_secret(workspace_id, old_ref)
        return conn

    def accept_handshake(self, connection_id: uuid.UUID, *, secret: str | None = None) -> bool:
        """Whether a provider's set-up request is the one an administrator is waiting for.

        Anyone who knows the address can send one. So it counts only while a person has just
        asked for it, once, and a ``secret`` (Asana's) is kept only where there is none.
        """
        with self._sf() as session:
            conn = session.get(PMConnection, connection_id, with_for_update=True)
            if conn is None:
                return False
            config = dict(conn.config or {})
            until = config.pop("webhook_setup_until", None)
            if until is None or datetime.fromisoformat(until) <= _now():
                return False
            if secret is not None:
                if not secret.strip() or conn.webhook_secret_ref:
                    return False
                conn.webhook_secret_ref, _ = self._put_webhook_secret(
                    conn.workspace_id, conn.provider, conn.external_project_key, secret
                )
            conn.config = config
            workspace_id = conn.workspace_id
            session.commit()
        self._audit.record(
            category=AuditCategory.SYSTEM,
            action="pm_webhook_handshake",
            workspace_id=workspace_id,
            connection_id=str(connection_id),
        )
        return True

    def disconnect(self, workspace_id: uuid.UUID, connection_id: uuid.UUID) -> PMConnection:
        """Best-effort unregister webhook + mark disabled; retain links + audit."""
        with self._sf() as session:
            conn = self._load(session, workspace_id, connection_id)
            conn.status = PMConnectionStatus.DISABLED
            session.commit()
            session.refresh(conn)
            session.expunge(conn)
        self._audit.record(
            category=AuditCategory.SYSTEM,
            action="pm_disconnect",
            workspace_id=workspace_id,
            connection_id=str(connection_id),
        )
        return conn

    # ------------------------------------------------------------------ #
    # health                                                             #
    # ------------------------------------------------------------------ #

    async def test_connection(
        self, workspace_id: uuid.UUID, connection_id: uuid.UUID
    ) -> HealthResult:
        with self._sf() as session:
            conn = self._load(session, workspace_id, connection_id)
            session.expunge(conn)
        adapter = self._build_adapter(conn)
        start = time.perf_counter()
        health = await adapter.get_connection_health()
        latency = (time.perf_counter() - start) * 1000
        with self._sf() as session:
            live = self._load(session, workspace_id, connection_id)
            live.last_health_at = _now()
            if health.status == "connected":
                live.status = PMConnectionStatus.CONNECTED
                live.account_label = health.account or live.account_label
                live.granted_scopes = health.granted_scopes or live.granted_scopes
                live.last_health_error = None
            else:
                live.status = PMConnectionStatus.ERROR
                live.last_health_error = health.error
            session.commit()
        self._audit.record(
            category=AuditCategory.TOOL_CALL,
            action="pm_health",
            workspace_id=workspace_id,
            connection_id=str(connection_id),
            status="ok" if health.status == "connected" else "error",
            latency_ms=int(latency),
        )
        return health

    # ------------------------------------------------------------------ #
    # webhook intake                                                     #
    # ------------------------------------------------------------------ #

    def get_connection_any_workspace(self, connection_id: uuid.UUID) -> PMConnection | None:
        with self._sf() as session:
            conn = session.get(PMConnection, connection_id)
            if conn is not None:
                session.expunge(conn)
            return conn

    def receive_webhook(
        self, connection: PMConnection, body: bytes, headers: dict[str, str]
    ) -> tuple[int, WebhookEvent | None]:
        """Verify -> dedupe -> persist -> enqueue. Returns ``(status_code, event)``.

        The payload is a *hint*; the worker task (``scf.pm.process_webhook``)
        re-fetches authoritative state before the board write. 401 on bad
        signature. Enqueue failures never fail the response (fail-open + warn);
        skipped deliveries (disabled / outbound-only) are never enqueued.
        """
        adapter = self._build_adapter(connection)
        secret = self.webhook_secret(connection)
        if not adapter.verify_webhook(body, headers, secret or ""):
            return 401, None

        event = adapter.parse_webhook(body, headers)
        disabled = connection.status == PMConnectionStatus.DISABLED
        outbound_only = connection.sync_direction == PMSyncDirection.OUTBOUND_ONLY
        status = PMDeliveryStatus.RECEIVED
        if disabled or outbound_only:
            status = PMDeliveryStatus.SKIPPED
        elif event.payload.get("forge_run_marker"):
            # Spec M M2: SCF's own run-state comment echoed back by the
            # tracker (hidden ``<!-- scf:run:<id> -->`` marker) — never a
            # board write, never a dispatch.
            status = PMDeliveryStatus.ECHO_SUPPRESSED
        push = event.payload.get("push") if status == PMDeliveryStatus.RECEIVED else None
        if push:  # about the repository, not an issue: nothing for the board (#948)
            status = PMDeliveryStatus.SKIPPED

        payload_hash = hashlib.sha256(body).hexdigest()
        with self._sf() as session:
            # Dedupe on what is signed: the HMAC covers only the body, so the
            # unsigned delivery-id header alone cannot be the key — a replayed
            # signed body under a fresh delivery id is still a duplicate.
            # Two point queries, not an OR: the OR defeats the delivery-id
            # unique index and scans the table; the second query walks only
            # this connection's rows through its (connection, received) index.
            dupe = (
                session.execute(
                    select(PMWebhookDelivery.id)
                    .where(PMWebhookDelivery.delivery_id == event.delivery_id)
                    .limit(1)
                ).first()
                or session.execute(
                    select(PMWebhookDelivery.id)
                    .where(
                        PMWebhookDelivery.connection_id == connection.id,
                        PMWebhookDelivery.payload_hash == payload_hash,
                    )
                    .limit(1)
                ).first()
            )
            if dupe is not None:
                return 202, event
            delivery = PMWebhookDelivery(
                provider=connection.provider,
                connection_id=connection.id,
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                external_id=event.external_id,
                payload_hash=payload_hash,
                signature_valid=True,
                received_at=_now(),
                status=status,
                # Dispatch reads the hint from the row, so a delivery the
                # reprocess sweep re-enqueues can still dispatch (#380).
                hint=event.payload or None,
            )
            session.add(delivery)
            session.commit()
            delivery_row_id = delivery.id

        self._audit.record(
            category=AuditCategory.SYSTEM,
            action="pm_webhook",
            connection_id=str(connection.id),
            target=event.event_type,
            status=status.value,
            payload_hash=payload_hash,
        )
        if push:
            gitlab = connection.provider == PMProvider.GITLAB
            sync_pushed_sources(
                self._sf,
                RepoProvider.GITLAB if gitlab else RepoProvider.GITHUB,
                workspace_id=connection.workspace_id,
                **push,
            )
        if status == PMDeliveryStatus.RECEIVED:
            try:
                # Only the label-trigger trackers (spec M M3, #378) need the
                # parsed hint subset downstream (labels added / sender for
                # dispatch); other providers re-derive everything from the row.
                payload = event.payload if connection.provider in LABEL_TRIGGER_PROVIDERS else None
                self._enqueue_process_webhook(delivery_row_id, payload)
            except Exception:
                logger.warning(
                    "pm webhook accepted but worker enqueue failed "
                    "(delivery row %s, connection %s); the board write will not "
                    "run until the delivery is reprocessed",
                    delivery_row_id,
                    connection.id,
                    exc_info=True,
                )
        return 202, event

    # ------------------------------------------------------------------ #
    # links                                                              #
    # ------------------------------------------------------------------ #

    def list_links(
        self,
        workspace_id: uuid.UUID,
        connection_id: uuid.UUID,
        *,
        state: PMSyncState | None = None,
    ) -> builtins.list[PMTaskLink]:
        with self._sf() as session:
            self._load(session, workspace_id, connection_id)  # tenant check / 404
            stmt = select(PMTaskLink).where(PMTaskLink.connection_id == connection_id)
            if state is not None:
                stmt = stmt.where(PMTaskLink.sync_state == state)
            rows = session.execute(stmt.order_by(PMTaskLink.created_at)).scalars().all()
            for r in rows:
                session.expunge(r)
            return list(rows)

    def list_queue(
        self, workspace_id: uuid.UUID, connection_id: uuid.UUID
    ) -> builtins.list[PMDispatchQueueEntry]:
        """The connection's waiting dispatch entries, in the order the worker picks them."""
        with self._sf() as session:
            self._load(session, workspace_id, connection_id)  # tenant check / 404
            rows = session.scalars(
                select(PMDispatchQueueEntry)
                .where(
                    PMDispatchQueueEntry.connection_id == connection_id,
                    PMDispatchQueueEntry.dropped_at.is_(None),
                )
                .order_by(*QUEUE_PICK_ORDER)
            ).all()
            for r in rows:
                session.expunge(r)
            return list(rows)

    def dispatch_pause(self, workspace_id: uuid.UUID) -> PMDispatchPause | None:
        """The workspace's issue-dispatch pause (#393), or None when dispatch runs."""
        with self._sf() as session:
            pause = session.scalar(
                select(PMDispatchPause).where(PMDispatchPause.workspace_id == workspace_id)
            )
            if pause is not None:
                session.expunge(pause)
            return pause

    def resume_dispatch(self, workspace_id: uuid.UUID, *, actor: str) -> bool:
        """Clear the pause, audit who did, and have the worker start queued issues.

        Returns False when dispatch was not paused (nothing to resume).
        """
        with self._sf() as session:
            pause = session.scalar(
                select(PMDispatchPause).where(PMDispatchPause.workspace_id == workspace_id)
            )
            if pause is None:
                return False
            reason, run_id = pause.reason, pause.run_id
            session.delete(pause)
            session.commit()
        self._audit.record(
            category=AuditCategory.SYSTEM,
            action="pm_dispatch_resumed",
            actor=actor,
            workspace_id=workspace_id,
            status="resumed",
            metadata={"paused_for": reason, "paused_by_run": str(run_id) if run_id else None},
        )
        self._enqueue_resume_dispatch(workspace_id)
        return True

    # ------------------------------------------------------------------ #
    # internals                                                          #
    # ------------------------------------------------------------------ #

    def _load(
        self,
        session: Session,
        workspace_id: uuid.UUID,
        connection_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> PMConnection:
        conn = session.get(PMConnection, connection_id, with_for_update=lock or None)
        if conn is None or conn.workspace_id != workspace_id:
            raise PMConnectionNotFound(str(connection_id))
        return conn

    def _build_adapter(self, connection: PMConnection) -> PMAdapter:
        ctx = AdapterContext(
            connection_id=connection.id,
            workspace_id=connection.workspace_id,
            provider=ContractsProvider(connection.provider.value),
            external_project_key=connection.external_project_key,
            external_project_id=connection.external_project_id,
            external_base_url=connection.external_base_url,
            status_map=connection.status_map or {},
            priority_map=connection.priority_map or {},
            field_map=connection.field_map or {},
            config={
                "granted_scopes": connection.granted_scopes or [],
                **(connection.config or {}),
                # Server-set last so a stored config cannot spoof it; lets
                # adapter consumers (e.g. CREATE_EXTERNAL_ISSUE) refuse a
                # disabled connection without another lookup.
                "connection_status": connection.status.value,
                # What the provider signs, or names as the audience: the address it was given.
                "webhook_callback_url": (connection.config or {}).get("webhook_callback_url")
                or webhook_url(connection),
            },
        )
        transport = self._transport_factory(connection)
        return build_adapter(
            connection.provider.value,
            transport,
            ctx,
            auth_header=self._auth_header(connection),
        )

    def _auth_header(self, connection: PMConnection) -> str | None:
        if not connection.credential_ref:
            return None
        try:
            secret = self._vault.get_secret(
                connection.workspace_id, uuid.UUID(connection.credential_ref)
            )
        except (SecretNotFoundError, ValueError):
            return None
        config = connection.config or {}
        return token_header(
            ContractsProvider(connection.provider.value),
            connection.auth_type.value,
            secret,
            email=config.get("api_token_email") or "",
            api_key=config.get("api_key") or "",
        )

    def _forget_secret(self, workspace_id: uuid.UUID, ref: str | None) -> None:
        if ref:
            with contextlib.suppress(SecretNotFoundError, ValueError):
                self._vault.delete_secret(workspace_id, uuid.UUID(ref))

    def _put_webhook_secret(
        self,
        workspace_id: uuid.UUID,
        provider: PMProvider,
        project_key: str,
        secret: str | None = None,
    ) -> tuple[str, str]:
        """Store a webhook secret, a new one by default; its vault reference and the secret."""
        secret = secret or secrets.token_hex(32)
        info = self._vault.put_secret(
            workspace_id=workspace_id,
            name=f"pm-webhook:{provider.value}:{project_key}",
            secret=secret,
            kind=APIKeyKind.INTEGRATION_TOKEN,
            provider=provider.value,
        )
        return str(info.id), secret

    def webhook_secret(self, connection: PMConnection) -> str | None:
        if not connection.webhook_secret_ref:
            return None
        try:
            return self._vault.get_secret(
                connection.workspace_id, uuid.UUID(connection.webhook_secret_ref)
            )
        except (SecretNotFoundError, ValueError):
            return None


def _default_maps(provider: PMProvider) -> tuple[dict, dict]:
    """The provider's own outbound status and priority tables (``generic`` has none)."""
    try:
        mapping = importlib.import_module(f"scf_integrations.pm.{provider.value}.mapping")
    except ModuleNotFoundError:
        return {}, {}
    return dict(mapping.STATUS_OUT), dict(mapping.PRIORITY_OUT)


__all__ = [
    "ENTERED_SECRET_PROVIDERS",
    "HANDSHAKE_PROVIDERS",
    "PROCESS_WEBHOOK_TASK",
    "PMAddressRefused",
    "PMConfigRefused",
    "PMConflictExists",
    "PMConnectionAmbiguous",
    "PMConnectionNotFound",
    "PMConnectionService",
    "PMError",
    "enqueue_process_webhook",
    "webhook_url",
]
