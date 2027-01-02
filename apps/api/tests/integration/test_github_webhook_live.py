"""HARD-01 live webhook trust-boundary lane (creds-gated, opt-in).

Proves the webhook HMAC trust boundary against a **real** GitHub App delivery:
the App's delivery log is reachable via a minted App JWT, and the
``X-Hub-Signature-256`` HMAC over the exact delivery bytes verifies (AC11) while
a one-byte-tampered body is rejected.

Marked ``live_github`` + ``integration`` and **skips cleanly** without
``SCF_GITHUB_*`` creds so the default suite stays hermetic.

Deviation note (foundation-conforming): the as-built
``POST /integration/github/webhooks`` route (F03) verifies the HMAC and then
parses SCF's ``WebhookEvent`` envelope — it is not a raw-GitHub-payload
ingress. So the route-level 200/401 assertion drives a signed **envelope** (the
faithful test of the route's fail-closed behaviour), while the *real-delivery*
assertion exercises the signature primitive on the actual delivered bytes — the
security-critical half of AC11. Full raw-payload route ingestion is an F03
concern, not HARD-01.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scf_api.main import create_app
from scf_api.routers.integration import get_github_webhook_secret
from scf_contracts.env import getenv
from scf_integrations import (
    build_app_jwt,
    load_private_key,
    sign_github_payload,
    verify_github_signature,
)

pytestmark = [pytest.mark.integration, pytest.mark.live_github]


def _require(name: str) -> str:
    val = getenv(name)
    if not val:
        pytest.skip(
            f"live GitHub creds absent — set {name} to run the live webhook lane; "
            "see docs/runbooks/live-github.md"
        )
    return val


@pytest.fixture
def webhook_secret() -> str:
    return _require("SCF_GITHUB_WEBHOOK_SECRET")


@pytest.fixture
def client(authenticate_app: Callable[..., FastAPI], webhook_secret: str) -> Iterator[TestClient]:
    app = create_app()
    authenticate_app(app)
    app.dependency_overrides[get_github_webhook_secret] = lambda: webhook_secret
    with TestClient(app) as c:
        yield c


def _envelope() -> bytes:
    return json.dumps(
        {
            "source": "github",
            "event_type": "status",
            "payload": {
                "repository": {"full_name": getenv("SCF_GITHUB_TEST_REPO", "o/r")},
                "sha": "deadbeef",
                "state": "success",
                "context": "ci/build",
            },
        }
    ).encode()


def test_route_verifies_valid_signature_and_rejects_tamper(
    client: TestClient, webhook_secret: str
) -> None:
    """Route drives the real HMAC boundary: valid -> 200, tampered -> 401."""
    body = _envelope()
    good = client.post(
        "/integration/github/webhooks",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": sign_github_payload(webhook_secret, body),
        },
    )
    assert good.status_code == 200, good.text
    assert good.json()["state"] == "success"

    tampered = body.replace(b"success", b"failure")
    bad = client.post(
        "/integration/github/webhooks",
        content=tampered,
        headers={
            "Content-Type": "application/json",
            # Signature computed over the ORIGINAL body must not verify.
            "X-Hub-Signature-256": sign_github_payload(webhook_secret, body),
        },
    )
    assert bad.status_code == 401


def test_real_delivery_signature_verifies(webhook_secret: str) -> None:
    """AC11: a real delivery's HMAC verifies; a one-byte flip is rejected."""
    app_id = _require("SCF_GITHUB_APP_ID")
    key_path = getenv("SCF_GITHUB_APP_PRIVATE_KEY_PATH", "deploy/secrets/github-app.pem")
    if not os.path.exists(key_path):
        pytest.skip(f"App private key not found at {key_path!r}")
    api_url = getenv("SCF_GITHUB_API_URL", "https://api.github.com")

    jwt_token = build_app_jwt(app_id, load_private_key(key_path))
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {jwt_token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    with httpx.Client(base_url=api_url, headers=headers, timeout=15.0) as gh:
        listing = gh.get("/app/hook/deliveries", params={"per_page": 10})
        listing.raise_for_status()
        deliveries = listing.json()
        if not deliveries:
            pytest.skip(
                "the App has no recorded webhook deliveries yet — trigger one on "
                "the test repo (a push) then re-run; see docs/runbooks/live-github.md"
            )
        requests = []
        for delivery in deliveries:
            detail = gh.get(f"/app/hook/deliveries/{delivery['id']}")
            detail.raise_for_status()
            requests.append(detail.json().get("request") or {})

    # GitHub returns the payload parsed, not the bytes it signed, so rebuild them: compact
    # JSON, as GitHub sends it. Older deliveries may be signed with an earlier secret, so one
    # match is enough. A match cannot be luck.
    signed = [
        (json.dumps(r["payload"], separators=(",", ":"), ensure_ascii=False).encode(), sig)
        for r in requests
        if r.get("payload") is not None
        and (sig := (r.get("headers") or {}).get("X-Hub-Signature-256"))
    ]
    verified = [
        (raw, sig) for raw, sig in signed if verify_github_signature(webhook_secret, raw, sig)
    ]
    assert verified, (
        f"none of the App's last {len(requests)} deliveries ({len(signed)} signed) verifies with "
        "SCF_GITHUB_WEBHOOK_SECRET: it is not the App's secret, or no delivery was made since "
        "the secret was changed"
    )
    for raw, sig in verified:
        assert verify_github_signature(webhook_secret, raw + b" ", sig) is False
