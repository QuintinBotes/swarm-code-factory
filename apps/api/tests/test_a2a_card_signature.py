"""The Agent Card's signature, verified without the code that made it (#212)."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterator
from typing import Any

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from test_a2a_card import a2a_validator

from scf_api.db import get_db
from scf_api.main import create_app
from scf_api.services.attestation_keys import signing_key
from scf_api.settings import Settings, get_settings
from scf_db.models.attestation_key import AttestationSigningKey

PUBLIC_URL = "https://scf.example.com/api"
CARD = "/.well-known/agent-card.json"
JWKS = "/a2a/jwks.json"


@pytest.fixture
def client(agent_session: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A production-like install: a master key, no signing key made or set yet."""
    monkeypatch.setenv("SCF_SECRET_KEY", "a-master-secret-0123456789abcdefghij")
    monkeypatch.delenv("SCF_ATTEST_SIGNING_KEY", raising=False)
    monkeypatch.delenv("SCF_DEV_INSECURE", raising=False)
    app = create_app()
    app.dependency_overrides[get_db] = lambda: agent_session
    app.dependency_overrides[get_settings] = lambda: Settings(public_url=PUBLIC_URL)
    with TestClient(app) as c:
        yield c


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _verify(card: dict[str, Any], jwks: dict[str, Any]) -> dict[str, Any]:
    """As a client does with standard tooling; returns the protected header.

    SCF's card holds no default values, names no non-ASCII property and has no floats, so
    for it sorted compact JSON is RFC 8785's form.
    """
    [signature] = card["signatures"]
    unsigned = {k: v for k, v in card.items() if k != "signatures"}
    payload = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    token = f"{signature['protected']}.{_b64url(payload.encode())}.{signature['signature']}"
    header = jwt.get_unverified_header(token)
    key = jwt.PyJWKSet.from_dict(jwks)[header["kid"]]
    jwt.PyJWS().decode(token, key.key, algorithms=["EdDSA"])
    return header


def _set_env_key(session: Session, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("SCF_ATTEST_SIGNING_KEY", base64.b64encode(b"\x07" * 32).decode())
    return signing_key(session).keyid


def _use_stored_key(session: Session, monkeypatch: pytest.MonkeyPatch) -> str:
    return signing_key(session).keyid  # as the first attestation makes it


@pytest.mark.parametrize("configure", [_set_env_key, _use_stored_key])
def test_a_client_verifies_the_card_with_the_published_key(
    configure: Callable[[Session, pytest.MonkeyPatch], str],
    client: TestClient,
    agent_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keyid = configure(agent_session, monkeypatch)

    card, jwks = client.get(CARD).json(), client.get(JWKS).json()

    header = _verify(card, jwks)
    assert header == {"alg": "EdDSA", "typ": "JOSE", "kid": keyid, "jku": PUBLIC_URL + JWKS}
    assert list(a2a_validator("AgentCard").iter_errors(card)) == []


def test_a_change_to_any_field_breaks_the_signature(
    client: TestClient, agent_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_env_key(agent_session, monkeypatch)
    card, jwks = client.get(CARD).json(), client.get(JWKS).json()

    for field in set(card) - {"signatures"}:
        for changed in ({**card, field: "changed"}, {k: v for k, v in card.items() if k != field}):
            with pytest.raises(jwt.InvalidSignatureError):
                _verify(changed, jwks)
    nested = json.loads(json.dumps(card))
    nested["supportedInterfaces"][0]["url"] = "https://elsewhere.example.com/a2a"
    with pytest.raises(jwt.InvalidSignatureError):
        _verify(nested, jwks)


def test_the_key_set_needs_no_credentials_and_holds_no_private_key(
    client: TestClient, agent_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    keyid = _set_env_key(agent_session, monkeypatch)

    response = client.get(JWKS)

    assert response.status_code == 200
    [key] = response.json()["keys"]
    assert key["kid"] == keyid and set(key) == {"kty", "crv", "x", "kid", "use", "alg"}
    assert _b64url(b"\x07" * 32) not in response.text


def _no_key_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    """No key set, and none made by an attestation."""


def _development_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCF_SECRET_KEY")
    monkeypatch.setenv("SCF_DEV_INSECURE", "1")


def _malformed_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCF_ATTEST_SIGNING_KEY", "not a key")


@pytest.mark.parametrize("configure", [_no_key_yet, _development_key, _malformed_key])
def test_without_a_stable_key_the_card_is_unsigned(
    configure: Callable[[pytest.MonkeyPatch], None],
    client: TestClient,
    agent_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure(monkeypatch)

    card = client.get(CARD)

    assert card.status_code == 200 and card.json()["name"]
    assert "signature" not in card.text and "jku" not in card.text
    assert client.get(JWKS).json() == {"keys": []}
    assert "max-age=60" in card.headers["cache-control"]
    # An anonymous request made no key.
    assert agent_session.scalars(select(AttestationSigningKey)).all() == []


def test_the_card_is_served_unsigned_when_the_database_cannot_be_read(client: TestClient) -> None:
    unreachable = create_engine("postgresql+psycopg://nobody@127.0.0.1:9/none")
    client.app.dependency_overrides[get_db] = lambda: Session(unreachable)

    card, jwks = client.get(CARD), client.get(JWKS)

    assert card.status_code == jwks.status_code == 200
    assert card.json()["name"] and "signatures" not in card.json()
    assert jwks.json() == {"keys": []}
    assert "max-age=60" in card.headers["cache-control"]
    assert "max-age=60" in jwks.headers["cache-control"]
