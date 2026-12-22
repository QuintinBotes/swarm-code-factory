"""HARD-06 — the inbound Slack slash command.

``/integration/slack/commands`` is **signature-verified untrusted intake** (no
principal dep): the Slack v0 signature over the raw body is the only trust
boundary. It fails closed — 501 when the signing secret is unconfigured, 401 on
a bad/missing/stale signature.

All offline (no live Slack): signatures are built with the real
``sign_slack_payload`` so the verifier's algorithm is exercised end-to-end.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from urllib.parse import urlencode

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from scf_api.deps import Principal
from scf_api.main import create_app
from scf_api.routers.integration import get_slack_signing_secret
from scf_contracts import UserRole
from scf_integrations import sign_slack_payload

SIGNING_SECRET = "test-slack-signing-secret-0123456789abcdef"
# Self-contained principal (avoids importing the shadowed bare ``conftest`` name
# across the full-suite run, where a nested tests/sso/conftest.py collides).
WS_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c6")
USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000d7")
# A second, distinct workspace used only by the genuine cross-tenant test below —
# never the authenticated test principal's own workspace (WS_ID).
WS_ID_OTHER = uuid.UUID("00000000-0000-0000-0000-0000000000c7")


def _principal() -> Principal:
    return Principal(
        user_id=USER_ID,
        workspace_id=WS_ID,
        role=UserRole.ADMIN,
        email="slack-test@scf.local",
        auth_method="test",
        scopes=["*"],
    )


def _signed(secret: str, body: bytes, *, skew: int = 0) -> dict[str, str]:
    """Build Slack v0 signature headers against the real wall clock."""
    ts = str(int(time.time()) + skew)
    return {
        "X-Slack-Request-Timestamp": ts,
        "X-Slack-Signature": sign_slack_payload(secret, ts, body),
        "Content-Type": "application/x-www-form-urlencoded",
    }


def _build_app(
    authenticate_app: Callable[..., FastAPI],
    *,
    secret: str | None = SIGNING_SECRET,
) -> FastAPI:
    app = create_app()
    authenticate_app(app, _principal())
    app.dependency_overrides[get_slack_signing_secret] = lambda: secret
    return app


# --------------------------------------------------------------------------- #
# AC4 — /slack/commands: 501 unset, 401 bad/stale, 200 valid help             #
# --------------------------------------------------------------------------- #


def test_commands_501_when_secret_unset(authenticate_app: Callable[..., FastAPI]) -> None:
    app = _build_app(authenticate_app, secret=None)
    body = urlencode({"command": "/forge", "text": "help"}).encode()
    with TestClient(app) as c:
        resp = c.post("/integration/slack/commands", content=body, headers=_signed("x", body))
    assert resp.status_code == 501, resp.text


def test_commands_401_on_bad_signature(authenticate_app: Callable[..., FastAPI]) -> None:
    app = _build_app(authenticate_app)
    body = urlencode({"command": "/forge", "text": "help"}).encode()
    headers = _signed("the-wrong-secret", body)
    with TestClient(app) as c:
        resp = c.post("/integration/slack/commands", content=body, headers=headers)
    assert resp.status_code == 401, resp.text


def test_commands_401_on_missing_signature(authenticate_app: Callable[..., FastAPI]) -> None:
    app = _build_app(authenticate_app)
    body = urlencode({"command": "/forge", "text": "help"}).encode()
    with TestClient(app) as c:
        resp = c.post(
            "/integration/slack/commands",
            content=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    assert resp.status_code == 401, resp.text


def test_commands_401_on_stale_timestamp(authenticate_app: Callable[..., FastAPI]) -> None:
    app = _build_app(authenticate_app)
    body = urlencode({"command": "/forge", "text": "help"}).encode()
    headers = _signed(SIGNING_SECRET, body, skew=-400)  # older than the 300s window
    with TestClient(app) as c:
        resp = c.post("/integration/slack/commands", content=body, headers=headers)
    assert resp.status_code == 401, resp.text


def test_commands_200_help_for_valid_signed_request(
    authenticate_app: Callable[..., FastAPI],
) -> None:
    app = _build_app(authenticate_app)
    body = urlencode({"command": "/forge", "text": "help"}).encode()
    with TestClient(app) as c:
        resp = c.post(
            "/integration/slack/commands", content=body, headers=_signed(SIGNING_SECRET, body)
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["response_type"] == "ephemeral"
    assert data["blocks"]
    assert "forge" in json.dumps(data).lower()


def test_slack_offers_no_way_to_decide_an_approval() -> None:
    """A Slack user is not tied to a workspace member, so no route takes a decision (#951)."""
    slack = {p for p in create_app().openapi()["paths"] if p.startswith("/integration/slack/")}
    assert slack == {
        "/integration/slack/commands",
        "/integration/slack/digest",
        "/integration/slack/notify",
        "/integration/slack/paging",
    }


# --------------------------------------------------------------------------- #
# /forge status <run> — wired to the live agent-run store (Task 12)            #
#                                                                             #
# The slash command is unauthenticated untrusted intake (no SCF principal),  #
# so it resolves the owning workspace from the run id, then reads the run back        #
# through the normal workspace-scoped ``AgentRunStore.get`` path. Seeds via the #
# same store the runs API tests (test_agent_router.py) drive.                   #
# --------------------------------------------------------------------------- #


def _seeded_run_store(
    session: Session,
    *,
    status: object | None = None,
    n_steps: int = 2,
    workspace_id: uuid.UUID = WS_ID,
) -> tuple[object, object]:
    """A run store seeded with one ``workspace_id``-owned run (defaults to
    WS_ID; mirrors test_agent_router)."""
    from scf_api.routers.agent import AgentRunStore
    from scf_contracts import AgentRunResult, Step
    from scf_contracts.enums import RunStatus

    store = AgentRunStore(session)
    result = AgentRunResult(
        run_id=uuid.uuid4(),
        status=status if status is not None else RunStatus.SUCCEEDED,
        steps=[Step(index=i) for i in range(n_steps)],
    )
    store.put(result, workspace_id=workspace_id)
    return store, result


def _status_command(text: str) -> bytes:
    return urlencode({"command": "/forge", "text": text}).encode()


def test_status_command_returns_live_run_status(
    authenticate_app: Callable[..., FastAPI],
    agent_session: Session,
) -> None:
    from scf_api.routers.agent import get_agent_store

    store, result = _seeded_run_store(agent_session, n_steps=2)
    app = _build_app(authenticate_app)
    app.dependency_overrides[get_agent_store] = lambda: store
    body = _status_command(f"status {result.run_id}")  # type: ignore[attr-defined]
    with TestClient(app) as c:
        resp = c.post(
            "/integration/slack/commands", content=body, headers=_signed(SIGNING_SECRET, body)
        )
    assert resp.status_code == 200, resp.text
    text = json.dumps(resp.json())
    assert f"run {result.run_id}" in text  # type: ignore[attr-defined]
    assert "succeeded" in text  # the run's real status string, not the old stub
    assert "2 steps" in text  # step detail carried by the run record
    assert "not wired" not in text  # the stub is gone


def test_status_command_unknown_run_returns_not_found(
    authenticate_app: Callable[..., FastAPI],
    agent_session: Session,
) -> None:
    from scf_api.routers.agent import get_agent_store

    store, _ = _seeded_run_store(
        agent_session,
    )
    app = _build_app(authenticate_app)
    app.dependency_overrides[get_agent_store] = lambda: store
    unknown = uuid.uuid4()
    body = _status_command(f"status {unknown}")
    with TestClient(app) as c:
        resp = c.post(
            "/integration/slack/commands", content=body, headers=_signed(SIGNING_SECRET, body)
        )
    assert resp.status_code == 200, resp.text
    text = json.dumps(resp.json()).lower()
    assert "no run" in text and "found" in text  # the not-found copy
    assert "succeeded" not in text  # never leaks another run's status


def test_status_command_run_without_steps_omits_step_detail(
    authenticate_app: Callable[..., FastAPI],
    agent_session: Session,
) -> None:
    """A run with zero recorded steps renders its status with no step-count
    suffix: ``_run_status_body`` only appends ``(N steps)`` when the run
    actually carries any. (Previously misnamed
    ``test_status_command_cross_tenant_run_is_not_found`` — it seeded and read
    back a single workspace's own run, so it never exercised a second tenant;
    see ``test_status_command_cross_tenant_run_is_found_by_uuid`` below for the
    genuine cross-tenant case.)"""
    from scf_api.routers.agent import get_agent_store

    store, result = _seeded_run_store(agent_session, n_steps=0)
    app = _build_app(authenticate_app)
    app.dependency_overrides[get_agent_store] = lambda: store
    body = _status_command(f"status {result.run_id}")  # type: ignore[attr-defined]
    with TestClient(app) as c:
        resp = c.post(
            "/integration/slack/commands", content=body, headers=_signed(SIGNING_SECRET, body)
        )
    assert resp.status_code == 200, resp.text
    text = json.dumps(resp.json())
    assert f"run {result.run_id}: succeeded" in text  # type: ignore[attr-defined]
    assert "steps" not in text  # no step detail when the run carries no steps


def test_status_command_cross_tenant_run_is_found_by_uuid(
    authenticate_app: Callable[..., FastAPI],
    agent_session: Session,
) -> None:
    """The slash command carries no SCF tenant principal, so a run seeded
    under a different workspace (WS_ID_OTHER — never the authenticated test
    principal's own WS_ID) is still resolved and returned by UUID: ``owner_of``
    finds the true owning workspace and ``get`` reads the run back through
    that workspace's own scope, regardless of who is asking. This is the
    accepted residual posture recorded in the threat model
    (docs/security/threat-model.md, S5): after signature verification,
    object-UUID unguessability — not tenant matching — is the sole
    cross-tenant secrecy control on this surface."""
    from scf_api.routers.agent import get_agent_store

    store, result = _seeded_run_store(agent_session, n_steps=1, workspace_id=WS_ID_OTHER)
    app = _build_app(authenticate_app)
    app.dependency_overrides[get_agent_store] = lambda: store
    body = _status_command(f"status {result.run_id}")  # type: ignore[attr-defined]
    with TestClient(app) as c:
        resp = c.post(
            "/integration/slack/commands", content=body, headers=_signed(SIGNING_SECRET, body)
        )
    assert resp.status_code == 200, resp.text
    text = json.dumps(resp.json())
    assert f"run {result.run_id}: succeeded" in text  # type: ignore[attr-defined]
    assert "no run" not in text.lower()  # genuinely found, not the not-found copy


def test_status_command_malformed_id_returns_not_found(
    authenticate_app: Callable[..., FastAPI],
    agent_session: Session,
) -> None:
    from scf_api.routers.agent import get_agent_store

    store, _ = _seeded_run_store(
        agent_session,
    )
    app = _build_app(authenticate_app)
    app.dependency_overrides[get_agent_store] = lambda: store
    body = _status_command("status not-a-uuid")
    with TestClient(app) as c:
        resp = c.post(
            "/integration/slack/commands", content=body, headers=_signed(SIGNING_SECRET, body)
        )
    assert resp.status_code == 200, resp.text
    text = json.dumps(resp.json()).lower()
    assert "no run" in text and "found" in text
