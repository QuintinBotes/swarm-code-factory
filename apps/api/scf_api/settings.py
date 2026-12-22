"""Application configuration (Pydantic Settings).

Settings are read from the environment with the ``SCF_`` prefix so they align
with the rest of the workspace (``SCF_DATABASE_URL`` is shared with ``scf_db``).
The names under the old prefix are read as deprecated fallbacks for one release
(:mod:`scf_contracts.env`, #595). ``get_settings`` is cached so the app and its
dependencies share a single resolved instance.
"""

from __future__ import annotations

import os
import warnings
from collections.abc import Mapping
from functools import lru_cache
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from pydantic import Field, model_validator
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from scf_api import __version__
from scf_contracts import env as scf_env

# Matches ``scf_db.session.DEFAULT_DATABASE_URL`` so the API and the data-model
# layer resolve to the same database when ``SCF_DATABASE_URL`` is unset.
DEFAULT_DATABASE_URL = "postgresql+psycopg://forge:forge@localhost:5432/forge"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"


def with_redis_password(url: str, password: str) -> str:
    """``url`` with ``password`` percent-encoded into it, unless it carries one already.

    The Helm chart (#405) gives a Redis URL without credentials and the password
    apart, from the operator's secret. Escaping lets a generated password hold
    ``@ / : #`` (redis-py and kombu unquote it again); a URL that already has a
    password wins, so an operator who still writes the full URL is unaffected.
    """
    parts = urlsplit(url)
    if not password or parts.password is not None:
        return url
    host = parts.netloc.rpartition("@")[2]
    netloc = f"{parts.username or ''}:{quote(password, safe='')}@{host}"
    return urlunsplit(parts._replace(netloc=netloc))


def redis_url_from_env() -> str:
    """The Redis URL every process uses: ``SCF_REDIS_URL`` plus ``SCF_REDIS_PASSWORD``."""
    return with_redis_password(
        scf_env.getenv("SCF_REDIS_URL", DEFAULT_REDIS_URL),
        scf_env.getenv("SCF_REDIS_PASSWORD", ""),
    )


def _scf_names(env_vars: Mapping[str, str | None]) -> dict[str, str | None]:
    """``env_vars`` (lower-cased keys) with each old-prefix name also under its new one.

    Applies :func:`scf_contracts.env.lookup`: the new name wins, the old one warns
    once, and different values under both raise ``EnvConflictError``.
    """
    upper = {key.upper(): value for key, value in env_vars.items()}
    resolved = dict(env_vars)
    for key in env_vars:
        new, old = scf_env.names(key.upper())
        if old is not None:
            resolved[new.lower()] = scf_env.lookup(upper.get, new)
    return resolved


class _ScfEnvSource(EnvSettingsSource):
    def _load_env_vars(self) -> Mapping[str, str | None]:
        return _scf_names(super()._load_env_vars())


class _ScfDotEnvSource(DotEnvSettingsSource):
    def _load_env_vars(self) -> Mapping[str, str | None]:
        return _scf_names(super()._load_env_vars())


class Settings(BaseSettings):
    """Runtime configuration for the SCF API service."""

    model_config = SettingsConfigDict(
        env_prefix="SCF_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Read ``SCF_X``, falling back to the deprecated ``SCF_X`` (#595)."""
        assert isinstance(dotenv_settings, DotEnvSettingsSource)
        return (
            init_settings,
            _ScfEnvSource(settings_cls),
            _ScfDotEnvSource(settings_cls, env_file=dotenv_settings.env_file),
            file_secret_settings,
        )

    app_name: str = "SCF API"
    version: str = __version__
    environment: str = "development"
    debug: bool = False

    # --- HARD-13 secrets & config hardening ---------------------------------
    # The instance master KEK. Required in production (the auth service refuses
    # to boot without it); ``SCF_SECRET_KEY_FILE`` may point at a mounted
    # Docker/K8s secret instead (the ``_FILE`` convention, honoured by the
    # secret provider). ``SECRET_KEY``/``SCF_ENV`` remain as one-release
    # deprecated aliases (see the model validator below).
    secret_key: str | None = None
    secret_key_version: int | None = None
    # Secret-provider backend: ``env`` (default), ``file`` (/run/secrets), or
    # ``vault`` (HashiCorp Vault KV-v2, integration-only).
    secret_provider: str = "env"
    secret_file_root: str = "/run/secrets"
    # Two-tier envelope encryption for BYOK secrets. Unset -> on in production,
    # off elsewhere (single-tier); an explicit value always wins.
    envelope_encryption: bool | None = None
    # Explicit opt-in to the dev-only process-ephemeral master key. NEVER set in
    # production — a missing SCF_SECRET_KEY otherwise fails closed.
    dev_insecure: bool = False
    # Default lifetime (seconds) for minted agent-runner tokens (auto-expiry).
    agent_token_ttl: int = 86_400
    # #256: the longest a run token lives. Unset, it lives as long as its run may: the
    # wall-clock limit plus the reconciler's grace; a value is used only when shorter.
    run_token_ttl_seconds: int | None = Field(default=None, gt=0)
    # #208: the routes an external runner executes parked runs through. Off by default and
    # refused in production: a runner's change has no attestation yet.
    runner_protocol_enabled: bool = False
    # How long a lease lasts without a renewal; its run then ends failed.
    runner_lease_seconds: int = Field(default=300, ge=30, le=3_600)
    # #261: the largest git bundle a runner may hand in with its result.
    runner_bundle_max_bytes: int = Field(default=16 * 1_048_576, gt=0)
    # HashiCorp Vault KV-v2 knobs (integration-only; secret_provider=vault).
    vault_addr: str | None = None
    vault_token: str | None = None
    vault_mount: str = "secret"
    # Unset: ``scf``, falling back to ``forge`` (the default before the rename) until 0.2.0.
    vault_path: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _empty_env_is_unset(cls, data: Any) -> Any:
        """Treat an empty string as "not set" for every non-string field.

        Compose writes ``VAR: ${VAR:-}`` to make a variable optional, and an
        unset one then arrives as ``""`` rather than being absent. For a string
        field that is harmless and intended; for a bool it is a hard
        ValidationError at import time, so the API refuses to start at all —
        which is how a single ``SCF_ALLOW_SCRIPTED_AGENT: ${...:-}`` took the
        whole dev stack down. Blanking a value in ``.env`` does the same.

        An empty value means the operator expressed no preference, so drop it and
        let the field default apply.
        """
        if not isinstance(data, dict):
            return data
        cleaned = dict(data)
        for name, field in cls.model_fields.items():
            for key in (name, name.upper()):
                if cleaned.get(key) == "" and field.annotation is not str:
                    cleaned.pop(key, None)
        return cleaned

    @model_validator(mode="before")
    @classmethod
    def _apply_legacy_aliases(cls, data: Any) -> Any:
        """Map the deprecated ``SECRET_KEY``/``SCF_ENV`` names (one release).

        These are the names the shipped compose files set. They are honoured for
        one release with a loud deprecation warning so an existing operator's
        deployment keeps booting while they migrate to ``SCF_SECRET_KEY`` /
        ``SCF_ENVIRONMENT``; the canonical name always wins when both are set.
        """
        if not isinstance(data, dict):
            return data
        provided = {k.lower() for k in data}

        legacy_env = scf_env.getenv("SCF_ENV")
        if (
            legacy_env
            and "environment" not in provided
            and scf_env.getenv("SCF_ENVIRONMENT") is None
        ):
            warnings.warn(
                "SCF_ENV is deprecated; set SCF_ENVIRONMENT instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            data["environment"] = legacy_env

        legacy_secret = os.environ.get("SECRET_KEY")
        if (
            legacy_secret
            and "secret_key" not in provided
            and scf_env.getenv("SCF_SECRET_KEY") is None
        ):
            warnings.warn(
                "SECRET_KEY is deprecated; set SCF_SECRET_KEY instead.",
                DeprecationWarning,
                stacklevel=2,
            )
            data["secret_key"] = legacy_secret
        return data

    # Mounted prefix for every *feature* router. ``/health`` and ``/`` stay at
    # the root so liveness probes are stable regardless of this value.
    api_prefix: str = ""

    database_url: str = DEFAULT_DATABASE_URL
    redis_url: str = DEFAULT_REDIS_URL
    # Inserted into ``redis_url`` (see ``with_redis_password``); never logged.
    redis_password: str = Field(default="", repr=False)

    # F01 board backend selection. ``memory`` (default) keeps the hermetic,
    # process-memory ``InMemoryBoardService`` (unit-test default, no Postgres);
    # ``db`` wires the Postgres-backed ``SqlAlchemyBoardService`` behind the same
    # frozen ``BoardService`` protocol. Read via ``SCF_BOARD_BACKEND``.
    board_backend: str = "memory"

    # Observability audit-store backend selection. ``memory`` (default) keeps the
    # hermetic, process-memory ``InMemoryAuditStore`` (unit-test default, no
    # Postgres); ``db`` wires the Postgres-backed ``DbAuditStore`` behind the same
    # frozen ``AuditStore`` protocol so the platform audit trail (and the MCP
    # db-path sink) is durably persisted. Read via ``SCF_AUDIT_BACKEND``.
    audit_backend: str = "memory"

    # F36 approval-repository backend selection. ``memory`` (default) keeps the
    # hermetic, process-memory ``InMemoryApprovalRepository`` (unit-test default,
    # no Postgres); ``db`` wires the Postgres-backed ``SqlAlchemyApprovalRepository``
    # behind the same ``ApprovalRepository`` protocol so approval gates + decisions
    # are durably persisted. Read via ``SCF_APPROVAL_BACKEND``.
    approval_backend: str = "memory"

    # Platform API-key backend selection. ``memory`` (default) keeps the hermetic,
    # process-memory ``InMemoryAPIKeyBackend`` (unit-test default, no Postgres);
    # ``db`` wires the Postgres-backed ``DbAPIKeyBackend`` behind the same
    # ``APIKeyBackend`` seam (``add`` / ``by_prefix`` / ``list`` / ``get``) onto the
    # ``platform_api_key`` table so minted keys, revocations, and last-used stamps
    # survive a restart. Read via ``SCF_APIKEY_BACKEND``.
    apikey_backend: str = "memory"

    # F23 traceability-projection repository backend selection. ``memory``
    # (default) keeps the hermetic, process-memory ``InMemoryProjectionRepository``
    # (unit-test default, no Postgres); ``db`` wires the Postgres-backed
    # ``SqlAlchemyProjectionRepository`` behind the same ``ProjectionRepository``
    # protocol so the F23 dashboard's denormalised projection (criterion links +
    # spec rollups, with the monotonic ``projection_version``) is durably
    # persisted. Read via ``SCF_PROJECTION_BACKEND``.
    projection_backend: str = "memory"

    # F29 policy-audit sink backend selection. ``memory`` (default) keeps the
    # hermetic, process-memory ``InMemoryPolicyAuditSink`` (unit-test default, no
    # Postgres); ``db`` wires the Postgres-backed ``DbPolicyAuditSink`` behind the
    # same ``PolicyAuditSink`` seam so each emitted ``policy.decision`` event lands
    # durably as an append-only ``policy_rule_evaluation`` row. Read via
    # ``SCF_POLICY_AUDIT_BACKEND``.
    policy_audit_backend: str = "memory"

    # F18 PM-sync link-repository backend selection. ``memory`` (default) keeps
    # the hermetic, process-memory ``InMemoryLinkRepository`` (the sync-engine
    # unit-test default, no Postgres); ``db`` wires the Postgres-backed
    # ``DbLinkRepository`` behind the same ``LinkRepository`` protocol so a
    # ``PMSyncEngine``'s SCF-task <-> external-issue links (and the loop-
    # suppression hashes) land durably on the ``pm_task_link`` table. Read via
    # ``SCF_PM_LINK_BACKEND``.
    pm_link_backend: str = "memory"

    # F36 policy-override grant-store backend selection (J5). ``memory`` (default)
    # keeps the hermetic, process-memory ``InMemoryGrantStore`` (unit-test default,
    # no Postgres); ``db`` wires the Postgres-backed ``DbGrantStore`` behind the
    # same ``mint`` / ``consume`` / ``all`` grant-store seam so single-use override
    # grants survive a restart and the single-active + atomic-consume invariants
    # are enforced by the database. Read via ``SCF_OVERRIDE_GRANT_BACKEND``.
    override_grant_backend: str = "memory"

    # Encrypted secret-vault store backend selection. ``memory`` (default) keeps
    # the hermetic, process-memory ``InMemorySecretStore`` (unit-test default, no
    # Postgres); ``db`` wires the Postgres-backed ``DbSecretStore`` behind the same
    # ``SecretStore`` seam (``add`` / ``get`` / ``list`` / ``remove`` + rotation's
    # ``all_records``) so envelope-encrypted BYOK secrets survive a restart. Only
    # ever holds ciphertext — plaintext is never persisted. Read via
    # ``SCF_SECRET_BACKEND``.
    secret_backend: str = "memory"

    # Explicit opt-in to the offline scripted agent model. OFF by default: a
    # deployment with no model provider must REFUSE an agent run, not fake one.
    # The scripted client finishes every objective cleanly, so falling back to it
    # silently made a run that did nothing indistinguishable from one that did
    # the work — the board moved, the task closed, the trace looked clean. Set
    # this only for offline demos and hermetic tests, never where a run's result
    # is trusted. Read via ``SCF_ALLOW_SCRIPTED_AGENT``.
    allow_scripted_agent: bool = False

    # Filesystem root for the spec engine's SDD artifacts (manifests, plans).
    spec_root: str = "specs"

    # Base directory of the checkouts ``POST /knowledge/sync`` and the ``/policy``
    # routes may read: a request's ``root`` / ``repo_root`` must resolve inside
    # ``<this>/<workspace_id>``. Unset, reading a server path is refused. Read
    # via ``SCF_KNOWLEDGE_SYNC_ROOT``.
    knowledge_sync_root: str | None = None

    # Integration credentials (BYOK). Unset by default so the overnight build
    # never makes live GitHub/Slack calls; configured per workspace in prod.
    github_token: str | None = None
    github_api_url: str = "https://api.github.com"
    # Shared secret GitHub signs webhook deliveries with (``X-Hub-Signature-256``).
    # Unset by default: the webhook ingest route rejects every delivery until a
    # secret is configured (fail-closed — an unsigned webhook is never trusted).
    github_webhook_secret: str | None = None
    # --- HARD-01 live GitHub App auth ---------------------------------------
    # When ``github_app_id`` + ``github_installation_id`` are set the integration
    # router mints its own short-lived installation tokens from the App private
    # key (loaded at call time from ``github_app_private_key_path``, never stored)
    # instead of using a static ``github_token``. The ``.pem`` is a file mount, a
    # PATH — its value is never an env var, never logged, never persisted.
    github_app_id: str | None = None
    github_app_private_key_path: str = "deploy/secrets/github-app.pem"
    github_installation_id: str | None = None
    # How long a run's pull request status (#388) is served from cache for one head.
    pull_request_status_ttl_seconds: float = Field(default=30.0, ge=0)
    # ``owner/repo`` used ONLY by the creds-gated live integration lane.
    github_test_repo: str | None = None
    slack_token: str | None = None
    slack_default_channel: str | None = None
    # --- HARD-06 live Slack integration -------------------------------------
    # Shared secret Slack signs inbound slash-command / interactivity requests
    # with (``X-Slack-Signature`` v0). Unset by default: the two inbound routes
    # return ``501 Not Configured`` until it is set (fail-closed — an unsigned
    # Slack callback is never trusted). Its value is never logged.
    slack_signing_secret: str | None = None
    # Bounded, rate-limit-aware outbound retries (honour Retry-After / 5xx backoff).
    slack_max_retries: int = 3
    slack_retry_base_delay_seconds: float = 0.5
    # Anti-replay window for inbound Slack signatures (Slack's guidance: 5 min).
    slack_signature_max_skew_seconds: int = 300

    # Per-provider alert webhook signing secrets (F17). Unset by default so the
    # corresponding webhook returns 501 Not Configured (fail-closed): an alert is
    # only trusted when its provider secret is configured and the signature over
    # the exact raw bytes verifies.
    pagerduty_webhook_secret: str | None = None
    datadog_webhook_secret: str | None = None
    sentry_webhook_secret: str | None = None
    grafana_webhook_secret: str | None = None

    # Recovery-monitoring knobs (F17).
    incident_recovery_window_seconds: int = 300
    incident_recovery_max_windows: int = 6

    # CORS — explicit list of allowed origins (JSON-encoded in the env var).
    # Locked down by default: no cross-origin access until a deployment names its
    # web origin(s). A wildcard ("*") is never combined with credentials (see
    # ``scf_api.main.create_app``) because that is a credential-leak vector.
    cors_origins: list[str] = []
    cors_allow_credentials: bool = True

    # SCF's own MCP server (spec I): browser Origins allowed to call
    # ``POST /mcp`` (JSON-encoded list). Empty by default — non-browser MCP
    # clients send no Origin; any present Origin not listed is refused (DNS
    # rebinding defence).
    mcp_allowed_origins: list[str] = []

    # OpenAPI docs (/docs, /redoc, /openapi.json). In production the pages are
    # forced OFF unless SCF_DOCS_ENABLED is *explicitly* set (info-disclosure
    # reduction, HARD-09); see ``docs_effectively_enabled``.
    docs_enabled: bool = True

    # --- HARD-09 edge security controls -------------------------------------
    # Per-caller request rate limit (token bucket, per-process). Keyed by the
    # presented API credential, falling back to client IP; /health is exempt.
    ratelimit_enabled: bool = True
    ratelimit_rpm: int = 120
    ratelimit_burst: int = 60
    # HARD-11: per-route rate-limit overrides for the expensive hot paths, as a
    # JSON map ``{route: "N/window"}`` (e.g. {"/knowledge/search": "30/minute"}).
    # Empty by default -> every route uses the default budget above.
    ratelimit_overrides: dict[str, str] = {}
    # Maximum request body size before 413 (1 MiB default).
    max_body_bytes: int = 1_048_576
    # A run's handoff carries every step, tool output included, so it gets its own bound.
    run_handoff_max_body_bytes: int = Field(default=16 * 1_048_576, gt=0)

    # --- HARD-11 reliability primitives -------------------------------------
    # Request idempotency: a retry carrying the same ``Idempotency-Key`` returns
    # the first response and runs the side effect once. Default-on; no-ops when a
    # request carries no key.
    idempotency_enabled: bool = True
    idempotency_ttl_seconds: int = 86_400
    # HTTP idempotency-store backend selection. ``memory`` (default) keeps the
    # hermetic, process-memory ``InMemoryIdempotencyStore`` (unit-test default, no
    # Postgres); ``db`` wires the Postgres-backed ``DbIdempotencyStore`` behind the
    # same ``IdempotencyStore`` protocol so the cached idempotency-key responses
    # survive a restart and dedup across processes. Read via
    # ``SCF_IDEMPOTENCY_BACKEND``.
    idempotency_backend: str = "memory"

    # RT-2 realtime fan-out backend selection. ``memory`` (default) forwards
    # emitted ``RealtimeEvent``s straight to the in-process ``ConnectionManager``
    # (single-worker, no external infra — the unit-test default); ``redis`` wires
    # the Redis pub/sub broadcaster (connecting to ``redis_url``) so a broadcast
    # on one API worker reaches sockets pinned to another. Read via
    # ``SCF_REALTIME_BACKEND``.
    realtime_backend: str = "memory"

    # Graceful-shutdown request drain grace: on SIGTERM readiness flips to 503 and
    # the app waits up to this long for in-flight requests before tearing down.
    shutdown_drain_seconds: int = 30
    # Promote readiness dependency checks (DB/Redis ping) to a hard gate. Off by
    # default so a dev/test instance stays ready without live backends; set true
    # in production so /health/ready reflects real dependency health.
    readiness_require_deps: bool = False
    # SSRF guard for admin-configured outbound URLs (embedder/reranker/MCP).
    # ``ssrf_allow_private`` opts self-hosted deployments into their own
    # private-network endpoints (loopback + metadata stay blocked);
    # ``outbound_allowlist`` names exact hostnames always permitted.
    ssrf_allow_private: bool = False
    outbound_allowlist: list[str] = []
    # #191: how long a held automatic action waits for a person before the SLA
    # sweep expires it, so a stale trigger never runs. ``SCF_HELD_ACTION_TTL_HOURS``.
    held_action_ttl_hours: int = Field(default=72, ge=1)

    # --- HARD-03 live cross-encoder reranker --------------------------------
    # Process-level reranker selection (BYOK keys are NOT stored here — they are
    # read on demand from the vault/env so they never land in a logged Settings
    # field). ``none`` (default, ADR-0018) builds no reranker and search reports
    # ``rerank: "off"`` (weighted-RRF order); ``jina``/``cohere``/``selfhosted``
    # build a budgeted, SSRF-guarded live client; ``fixture`` is test-only.
    # ``SCF_RERANK_ENABLED=false`` -> weighted-RRF only, no client.
    rerank_enabled: bool = True
    rerank_provider: str = "none"
    rerank_model: str | None = None
    # SSRF-validated base_url override; self-hosted also honours JINA_RERANKER_URL.
    rerank_base_url: str | None = None
    # Per-call latency budget (ms); exceeding it degrades to weighted-RRF.
    rerank_timeout_ms: int = 800
    # Max documents sent to the reranker per call (DoS bound).
    rerank_candidates: int = 50
    # Postgres statement timeout (ms) for each knowledge search query; past it
    # ``/knowledge/search`` answers 503. 0 turns the limit off.
    knowledge_search_timeout_ms: int = Field(default=5_000, ge=0)
    # Required to point a self-hosted reranker at a non-private (public) host.
    rerank_allow_insecure_url: bool = False

    # --- J retrieval: production embedder (spec J §2.5, ADR-0018) -----------
    # Unset (default) -> NO embedder: search runs BM25-only and reports
    # ``vector_leg: "unconfigured"``; indexing stores chunks without vectors.
    # ``openai-compatible`` -> HttpEmbeddingClient (SSRF-validated base_url);
    # ``local`` -> SentenceTransformerEmbeddingClient. The API key is NOT a
    # Settings field: it is read from ``SCF_EMBEDDING_API_KEY`` on demand so
    # it never lands in a logged settings object (mirrors the reranker key).
    embedding_provider: str | None = None
    embedding_model: str | None = None
    # SSRF-validated base_url override for the openai-compatible provider.
    embedding_base_url: str | None = None
    # Required for the openai-compatible provider (its output width cannot be
    # probed without a paid call) and must equal scf_db EMBEDDING_DIM (the
    # vector column width); a missing or mismatched value refuses at startup
    # (embedder construction), never on first insert.
    embedding_dimension: int | None = None

    @property
    def docs_effectively_enabled(self) -> bool:
        """Whether the OpenAPI doc pages should be served.

        Production forces docs off unless the operator explicitly set
        ``SCF_DOCS_ENABLED`` (the field appearing in ``model_fields_set``);
        every other environment honours the plain flag.
        """
        if self.environment == "production" and "docs_enabled" not in self.model_fields_set:
            return False
        return self.docs_enabled

    # F25 — workflow engine selection. ``postgres_fsm`` (default) keeps the V1
    # in-process FSM; ``temporal`` wires the V2 durable Temporal engine. The
    # detailed Temporal connection settings live in
    # ``scf_workflow.temporal.config.TemporalSettings`` (env vars without the
    # SCF_ prefix: WORKFLOW_ENGINE_BACKEND, TEMPORAL_*), the single source of
    # truth shared with both workers + the CLI.
    workflow_engine_backend: str = "postgres_fsm"

    # F33 — enterprise SSO (SAML + SCIM). ``public_url`` must be the externally
    # reachable HTTPS URL in production: the SP entity id, ACS URL, SP metadata
    # URL, and SCIM base URL are all derived from it.
    public_url: str = "http://localhost:8000"
    saml_clock_skew_seconds: int = 120
    saml_authnrequest_ttl_seconds: int = 600
    scim_token_bytes: int = 32
    # OIDC authorization-code flow: clock skew for ID-token exp/iat, lifetime of
    # the outstanding login transaction (state/nonce/PKCE), and JWKS cache TTL.
    oidc_clock_skew_seconds: int = 120
    oidc_transaction_ttl_seconds: int = 600
    oidc_jwks_cache_ttl_seconds: int = 3600
    # #260: how long a ``scf-cli admin sign-in-link`` link stays redeemable. Capped at
    # an hour: a value above it is refused when settings load.
    sign_in_link_ttl_seconds: int = Field(default=15 * 60, gt=0, le=3600)

    # F35 — benchmark suite & public leaderboard. The public, unauthenticated,
    # read-only ``/public/*`` router is DISABLED by default (self-hosted privacy:
    # a fresh instance never accidentally publishes internal eval data). Env vars
    # carry the workspace-wide SCF_ prefix (deviation from the F35 draft's
    # bare names, conforming to every other setting here).
    public_leaderboard_enabled: bool = False
    # Filesystem root holding <slug>/<version>/manifest.yaml benchmark suites;
    # None -> the suites packaged inside scf_eval (benchmarks/).
    benchmark_dir: str | None = None
    benchmark_verify_epsilon: float = 0.005
    benchmark_submission_max_bytes: int = 52_428_800
    # Per-IP request budget per 60s window on the public leaderboard routes.
    leaderboard_public_rate_limit: int = 60
    leaderboard_cache_ttl_seconds: int = 60
    # F41 Self-Eval Gate: when true, an admin config change (AO role-config /
    # settings) is refused if it regresses the workspace's private-suite
    # resolution rate below the recorded baseline. OFF by default so an
    # unconfigured instance (no private suite / no baseline) is never gated; the
    # gate is additionally a no-op on cold start. See docs/self-hosting.
    self_eval_enforce: bool = False

    @model_validator(mode="after")
    def _redis_url_carries_the_password(self) -> Settings:
        self.redis_url = with_redis_password(self.redis_url, self.redis_password)
        return self

    @model_validator(mode="after")
    def _production_refuses_external_runners(self) -> Settings:
        if self.environment == "production" and self.runner_protocol_enabled:
            raise ValueError(
                "SCF_RUNNER_PROTOCOL_ENABLED is refused in production: an external runner's "
                "change cannot be attested yet"
            )
        return self

    @model_validator(mode="after")
    def _production_stores_are_durable(self) -> Settings:
        """Refuse a production process whose state would live in its own memory.

        The ``memory`` backends and the relative ``spec_root`` are test defaults
        (ADR-0007): a deployment that forgets one loses that state on restart and
        diverges between replicas, so it fails at boot instead (#366).
        """
        if self.environment != "production":
            return self
        offending = [
            f"SCF_{name.upper()}={getattr(self, name)}"
            for name in DURABLE_STORE_BACKENDS
            if getattr(self, name) == "memory"
        ]
        if not os.path.isabs(self.spec_root):
            offending.append(f"SCF_SPEC_ROOT={self.spec_root} (must be an absolute path)")
        if offending:
            raise ValueError(
                "production refuses in-memory stores; set a durable backend for: "
                + ", ".join(offending)
            )
        return self


#: Store seams production refuses to leave at ``memory``: the set the compose
#: stacks select (``x-persistence-env`` in deploy/docker-compose.yml).
DURABLE_STORE_BACKENDS = (
    "apikey_backend",
    "approval_backend",
    "audit_backend",
    "board_backend",
    "override_grant_backend",
    "pm_link_backend",
    "policy_audit_backend",
    "projection_backend",
    "secret_backend",
    "realtime_backend",
)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide cached :class:`Settings` instance."""
    return Settings()
