"""SCF API application entrypoint.

``create_app`` is the application factory; ``app`` is the module-level instance
uvicorn serves (``uvicorn scf_api.main:app``). Every feature router is mounted
here once, in Phase 0, so Phase-1 tasks only ever edit their own router module.
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import OperationalError

from scf_api.auth.vault import SecretExpiredError
from scf_api.middleware import install_middleware, lifespan
from scf_api.observability.redaction import install_log_redaction
from scf_api.routers import FEATURE_ROUTERS, HEALTH_ROUTER
from scf_api.routers.a2a import card_router as a2a_card_router
from scf_api.routers.knowledge import DOCUMENTS_PATH, FILES_PATH, MAX_DOCUMENT_BODY_BYTES
from scf_api.routers.run_record import HANDOFF_PATH
from scf_api.routers.world_vocabulary import VOCABULARY_IMPORT_PATH
from scf_api.security import (
    BodySizeLimitMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
)
from scf_api.services.external_runs import RUNNER_RESULT_PATH
from scf_api.settings import Settings, get_settings
from scf_api.sso.errors import ScimApiError
from scf_contracts.sso import ScimError
from scf_obs.telemetry import setup_telemetry
from scf_reader.kinds import MAX_RECORDING_BYTES
from scf_world.vocabulary_file import MAX_BYTES


class ServiceInfo(BaseModel):
    """Root payload describing the running service."""

    name: str
    version: str
    environment: str
    docs_url: str | None = None


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build a configured :class:`FastAPI` instance.

    Accepts an explicit ``settings`` (handy for tests) and otherwise resolves the
    process-wide cached settings.
    """
    cfg = settings or get_settings()

    # F38: one shared telemetry init per service. Env-driven (OBS_ENABLED
    # defaults false -> no-op providers + JSON logging only), idempotent, and
    # never raises — the app boots identically with or without the
    # observability stack (spec AC1/AC18).
    setup_telemetry("scf-api")

    # HARD-13: install the structural log-redaction filter on the root + ASGI
    # loggers so an accidental ``logger.info(secret)`` anywhere is scrubbed at
    # the sink, not left to call-site discipline. Idempotent across app builds.
    install_log_redaction()

    # HARD-09: OpenAPI docs are forced off in production unless the operator
    # explicitly sets SCF_DOCS_ENABLED (info-disclosure reduction). The
    # openapi.json document itself is gated too, not just the UI pages.
    docs_on = cfg.docs_effectively_enabled
    app = FastAPI(
        title=cfg.app_name,
        version=cfg.version,
        description="SCF — OSS engineering orchestration platform API.",
        docs_url="/docs" if docs_on else None,
        redoc_url="/redoc" if docs_on else None,
        openapi_url="/openapi.json" if docs_on else None,
        # HARD-11: graceful shutdown — startup marks the process serving; SIGTERM
        # flips readiness to 503, drains in-flight requests, then disposes the DB
        # engine / Redis pool / telemetry exporters.
        lifespan=lifespan,
    )

    # HARD-09 edge controls. ``add_middleware`` wraps outside-in (the last one
    # added runs first), so adding headers -> rate limit -> body limit yields
    # the required order: body limit outermost, then rate limit, then headers.
    app.add_middleware(SecurityHeadersMiddleware)
    if cfg.ratelimit_enabled:
        app.add_middleware(
            RateLimitMiddleware,
            rate_per_min=cfg.ratelimit_rpm,
            burst=cfg.ratelimit_burst,
            overrides=cfg.ratelimit_overrides,
        )
    app.add_middleware(
        BodySizeLimitMiddleware,
        max_bytes=cfg.max_body_bytes,
        path_limits={
            HANDOFF_PATH: cfg.run_handoff_max_body_bytes,
            # A file of the largest size, and what JSON adds to it.
            VOCABULARY_IMPORT_PATH: max(cfg.max_body_bytes, 2 * MAX_BYTES),
            DOCUMENTS_PATH: MAX_DOCUMENT_BODY_BYTES,
            FILES_PATH: MAX_RECORDING_BYTES,  # the route has a lower limit for other files
            # The bundle in base64, and what the result carries besides.
            RUNNER_RESULT_PATH: cfg.runner_bundle_max_bytes * 4 // 3 + cfg.max_body_bytes,
        },
    )

    if cfg.cors_origins:
        allow_credentials = cfg.cors_allow_credentials
        # A wildcard origin combined with credentials is forbidden by the CORS
        # spec and a credential-leak vector (the browser would receive a
        # reflected origin + ``Allow-Credentials: true``). If a deployment
        # configures both, fail safe: keep the wildcard but drop credentials.
        if "*" in cfg.cors_origins and allow_credentials:
            allow_credentials = False
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cfg.cors_origins,
            allow_credentials=allow_credentials,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    # F33: SCIM protocol errors must serialize as RFC 7644 Error resources
    # (top-level ``schemas``/``status``/``scimType``), not FastAPI's
    # ``{"detail": ...}`` envelope — IdP provisioning engines parse this shape.
    @app.exception_handler(ScimApiError)
    async def _scim_error_handler(_request: Request, exc: ScimApiError) -> JSONResponse:
        body = ScimError(status=str(exc.status), scimType=exc.scim_type, detail=exc.detail)
        return JSONResponse(
            status_code=exc.status,
            content=body.model_dump(exclude_none=True),
            media_type="application/scim+json",
        )

    # HARD-13: a BYOK secret resolved past its ``expires_at`` surfaces as
    # HTTP 409 ("rotate this credential") wherever it is used, not a 500 —
    # the spec's automatic-expiry guarantee for stored credentials.
    @app.exception_handler(SecretExpiredError)
    async def _secret_expired_handler(_request: Request, _exc: SecretExpiredError) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={"detail": "secret has expired; rotate this credential"},
        )

    # The request waited too long for a lock (``db.limit_lock_waits``): nothing was changed.
    @app.exception_handler(OperationalError)
    async def _locked_handler(_request: Request, exc: OperationalError) -> JSONResponse:
        if getattr(exc.orig, "sqlstate", None) != "55P03":  # lock_not_available
            raise exc
        return JSONResponse(
            status_code=503,
            content={"detail": "The data is locked by other work; try again."},
            headers={"Retry-After": "5"},
        )

    # A refused value may be a credential, so a 422 says where it was and not what it was.
    @app.exception_handler(RequestValidationError)
    async def _validation_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        detail = [{k: v for k, v in e.items() if k != "input"} for e in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(detail)})

    # Expose the resolved settings on app.state so dependency-free routes (e.g.
    # the drain-aware readiness probe) can read this app's config rather than the
    # process-wide cached instance.
    app.state.settings = cfg

    # Health/liveness at the root; feature routers under the configurable prefix.
    app.include_router(HEALTH_ROUTER)

    # RT-1: the board-push WebSocket mounts at the app ROOT (``/ws``), not under
    # the API prefix — it must match the URL the web board hook opens
    # (``NEXT_PUBLIC_WS_URL`` / ``ws://localhost:8000/ws``), exactly like the
    # root-mounted health probes.
    from scf_api.routers.realtime import router as realtime_router

    app.include_router(realtime_router)
    # A2A clients look for the Agent Card at the root, whatever the API prefix (#211).
    app.include_router(a2a_card_router)
    prefix = cfg.api_prefix.rstrip("/")
    for router in FEATURE_ROUTERS:
        app.include_router(router, prefix=prefix)

    # F35: the public, unauthenticated, read-only leaderboard router mounts at
    # the app root ONLY when explicitly enabled (self-hosted privacy default:
    # disabled -> every /public/* path 404s and internal eval data never leaks).
    if cfg.public_leaderboard_enabled:
        from scf_api.routers.public_leaderboard import router as public_leaderboard_router

        app.include_router(public_leaderboard_router)

    # #208: the external runner protocol, off by default.
    if cfg.runner_protocol_enabled:
        from scf_api.routers.runner import router as runner_router

        app.include_router(runner_router, prefix=prefix)

    @app.get("/", response_model=ServiceInfo, tags=["health"], summary="Service info")
    def root() -> ServiceInfo:
        return ServiceInfo(
            name=cfg.app_name,
            version=cfg.version,
            environment=cfg.environment,
            docs_url="/docs" if docs_on else None,
        )

    # HARD-11: mount the reliability layer last so it wraps outermost — a replayed
    # idempotent request short-circuits before rate-limit consumption, and the
    # in-flight counter feeds the lifespan drain.
    install_middleware(app, cfg)

    return app


app = create_app()
