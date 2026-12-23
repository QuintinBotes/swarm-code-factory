"""The public A2A Agent Card (#211)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from sqlalchemy.orm import Session

from scf_api.db import get_db
from scf_api.main import create_app
from scf_api.settings import Settings, get_settings

FIXTURE = Path(__file__).parent / "fixtures" / "a2a" / "a2a-v1.0.1.schema.json"
PUBLIC_URL = "https://scf.example.com/api"
CARD = "/.well-known/agent-card.json"


def a2a_validator(message: str) -> Draft202012Validator:
    """The vendored schema of one protobuf message, by its name (``AgentCard``)."""
    definitions = json.loads(FIXTURE.read_text(encoding="utf-8"))["definitions"]
    schemas = {title.replace(" ", ""): schema for title, schema in definitions.items()}
    registry: Registry[Any] = Registry()
    for name, schema in schemas.items():
        for package in ("lf.a2a.v1", "google.protobuf"):
            registry = registry.with_resource(
                f"{package}.{name}.jsonschema.json", Resource.from_contents(schema)
            )
    return Draft202012Validator(schemas[message], registry=registry)


@pytest.fixture
def app(agent_session: Session) -> FastAPI:
    app = create_app()
    app.dependency_overrides[get_db] = lambda: agent_session
    app.dependency_overrides[get_settings] = lambda: Settings(public_url=PUBLIC_URL + "/")
    return app


@pytest.fixture
def card(app: FastAPI) -> dict[str, Any]:
    response = TestClient(app).get(CARD)
    assert response.status_code == 200, response.text
    return response.json()


def test_the_card_needs_no_credentials_and_may_be_cached(app: FastAPI) -> None:
    response = TestClient(app).get(CARD)

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert "max-age=" in response.headers["cache-control"] and response.headers["etag"]


def test_the_card_has_every_required_field(card: dict[str, Any]) -> None:
    for field in (
        "name",
        "description",
        "version",
        "supportedInterfaces",
        "defaultInputModes",
        "defaultOutputModes",
        "skills",
    ):
        assert card[field], field
    assert isinstance(card["capabilities"], dict)
    for skill in card["skills"]:
        assert all(skill[field] for field in ("id", "name", "description", "tags"))
    for interface in card["supportedInterfaces"]:
        assert interface["protocolBinding"] == "JSONRPC" and interface["protocolVersion"] == "1.0"


def test_the_card_matches_the_published_schema(card: dict[str, Any]) -> None:
    validator = a2a_validator("AgentCard")

    assert list(validator.iter_errors(card)) == []
    # The check reaches nested messages: an unknown field in an interface is refused.
    card["supportedInterfaces"][0]["protocol"] = "x"
    assert list(validator.iter_errors(card))


def test_every_declared_interface_is_served(app: FastAPI, card: dict[str, Any]) -> None:
    client = TestClient(app)
    for interface in card["supportedInterfaces"]:
        assert interface["url"].startswith(PUBLIC_URL + "/")
        path = interface["url"].removeprefix(PUBLIC_URL)
        assert client.post(path, json={}).status_code == 401, "served, behind credentials"


def test_the_card_is_the_same_for_every_caller_and_names_only_the_public_address(
    app: FastAPI, card: dict[str, Any], authenticate_app: Callable[..., FastAPI]
) -> None:
    authenticate_app(app)
    client = TestClient(app, base_url="http://api.internal:8000")
    as_caller = client.get(CARD, headers={"Authorization": "Bearer key", "X-Forwarded-Host": "x"})

    assert as_caller.json() == card
    text = json.dumps(card)
    assert "00000000-0000-0000-0000" not in text and "internal" not in text and 'key"' not in text
    hosts = {urlsplit(word.strip('",')).hostname for word in text.split() if "://" in word}
    assert hosts == {"scf.example.com"}
