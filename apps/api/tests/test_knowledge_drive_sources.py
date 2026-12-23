"""Shared drives and cloud storage as knowledge sources (#780): connecting one, and its key."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.crypto import HmacAeadCipher, generate_key
from scf_api.auth.service import get_auth_service
from scf_api.auth.vault import SecretVault
from scf_api.auth.vault_db import DbSecretStore
from scf_api.deps import Principal
from scf_api.main import create_app
from scf_api.routers import knowledge as knowledge_router
from scf_api.routers.knowledge import get_knowledge_session_factory
from scf_api.services.drives import forget_key
from scf_contracts import UserRole
from scf_db.models import AuditLog, KnowledgeSource, Secret, Workspace

#: Mirrors ``conftest.py``'s test workspace.
WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
OTHER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
MARKER = "marker-key-of-the-drive"

DRIVES: dict[str, dict[str, Any]] = {
    "webdav": {"url": "https://cloud.example.com/dav/docs", "user": "ann", "password": MARKER},
    "s3": {
        "url": "https://s3.example.com",
        "bucket": "papers",
        "prefix": "team/",
        "access_key": "someone",
        "secret_key": MARKER,
    },
    "notion": {"token": MARKER},
    "gdrive": {"folder": "0AbC-d_e", "key": json.dumps({"private_key": MARKER})},
}
URIS = {
    "webdav": "https://cloud.example.com/dav/docs",
    "s3": "https://s3.example.com/papers/team/",
    "notion": "https://www.notion.so",
    "gdrive": "https://drive.google.com/drive/folders/0AbC-d_e",
}


def _drive(kind: str, **changed: Any) -> dict[str, Any]:
    return {"drive": {"connector": kind, **DRIVES[kind], **changed}}


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    sf = sessionmaker(bind=db_engine, expire_on_commit=False, class_=Session)
    with sf() as session:
        for workspace, slug in ((WORKSPACE_ID, "mine"), (OTHER_ID, "other")):
            session.add(Workspace(id=workspace, name=slug, slug=slug))
        session.commit()
    return sf


@pytest.fixture
def vault(factory: sessionmaker[Session]) -> SecretVault:
    return SecretVault(cipher=HmacAeadCipher(generate_key()), store=DbSecretStore(factory))


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    ids: list[str] = []
    monkeypatch.setattr(
        knowledge_router,
        "enqueue_connector_sync",
        lambda source_id, sync_run_id: ids.append(source_id),
    )
    return ids


@pytest.fixture
def client_for(
    factory: sessionmaker[Session],
    vault: SecretVault,
    authenticate_app: Callable[..., FastAPI],
    started: list[str],
) -> Callable[..., TestClient]:
    def make(role: UserRole = UserRole.ADMIN, workspace: uuid.UUID = WORKSPACE_ID) -> TestClient:
        principal = Principal(user_id=uuid.uuid4(), workspace_id=workspace, role=role)
        app = authenticate_app(create_app(), principal)
        app.dependency_overrides[get_knowledge_session_factory] = lambda: factory
        app.dependency_overrides[get_auth_service] = lambda: SimpleNamespace(vault=vault)
        return TestClient(app)

    return make


def _held(factory: sessionmaker[Session], vault: SecretVault) -> list[dict[str, str]]:
    """Every key in the vault."""
    with factory() as session:
        ids = session.scalars(select(Secret.id)).all()
    return [json.loads(vault.get_secret(WORKSPACE_ID, one)) for one in ids]


@pytest.mark.parametrize("kind", DRIVES)
def test_a_drive_is_connected_and_only_the_vault_holds_its_key(
    client_for, factory, vault, started, kind, caplog
) -> None:
    client = client_for()
    with caplog.at_level(logging.DEBUG):
        made = client.post("/knowledge/sources", json={**_drive(kind), "refresh_minutes": 60})
    assert made.status_code == 201, made.text
    source = made.json()
    assert (source["uri"], source["syncable"]) == (URIS[kind], True)
    assert source["next_refresh_at"] is not None
    assert started == [source["id"]]
    assert MARKER in json.dumps(_held(factory, vault))

    with factory() as session:
        row = session.scalars(select(KnowledgeSource)).one()
        entries = session.scalars(select(AuditLog)).all()
        kept = json.dumps(row.config) + "".join(str(vars(entry)) for entry in entries)
        assert "knowledge_source.drive_connected" in [entry.action for entry in entries]
    listed = client.get("/knowledge/sources").text
    assert MARKER not in made.text + listed + kept + caplog.text


def test_one_place_is_connected_once_but_notions_cannot_be_told_apart(
    client_for, factory, vault
) -> None:
    client = client_for()
    for kind, second in (("webdav", 409), ("s3", 409), ("gdrive", 409), ("notion", 201)):
        assert client.post("/knowledge/sources", json=_drive(kind)).status_code == 201
        assert client.post("/knowledge/sources", json=_drive(kind)).status_code == second
    assert len(_held(factory, vault)) == 5  # a refused one leaves no key behind


@pytest.mark.parametrize("role", [UserRole.MEMBER, UserRole.VIEWER])
def test_only_an_admin_connects_checks_and_changes_a_key(client_for, factory, vault, role) -> None:
    made = client_for().post("/knowledge/sources", json=_drive("webdav")).json()
    client = client_for(role)
    key = {"key": {"user": "eve", "password": "other"}}
    assert client.post("/knowledge/sources", json=_drive("s3")).status_code == 403
    assert client.post("/knowledge/sources/check", json=_drive("s3")).status_code == 403
    assert client.put(f"/knowledge/sources/{made['id']}/key", json=key).status_code == 403
    assert _held(factory, vault) == [{"user": "ann", "password": MARKER}]


@pytest.mark.parametrize(
    "body",
    [
        _drive("webdav", url="http://cloud.example.com/dav"),
        _drive("webdav", url="file:///etc/passwd"),
        _drive("webdav", url="https://ann@cloud.example.com/dav"),
        _drive("webdav", url="https://cloud.example.com/dav?x=1"),
        _drive("webdav", bucket="x"),
        _drive("webdav", password=""),
        _drive("s3", bucket="../other"),
        _drive("gdrive", folder="a' or 'b"),
        {"drive": {"connector": "ftp", "password": MARKER}},
        {**_drive("webdav"), "url": "https://example.com/"},
    ],
)
def test_a_body_that_is_wrong_is_refused_without_repeating_the_key(
    client_for, factory, vault, body
) -> None:
    resp = client_for().post("/knowledge/sources", json=body)
    assert resp.status_code == 422, resp.text
    assert MARKER not in resp.text
    assert _held(factory, vault) == []


def test_a_new_key_takes_the_place_of_the_old_one(client_for, factory, vault) -> None:
    client = client_for()
    made = client.post("/knowledge/sources", json=_drive("webdav")).json()
    url = f"/knowledge/sources/{made['id']}/key"
    assert client.put(url, json={"key": {"user": "bob", "password": "new"}}).status_code == 204
    assert _held(factory, vault) == [{"user": "bob", "password": "new"}]
    with factory() as session:
        actions = session.scalars(select(AuditLog.action).order_by(AuditLog.seq)).all()
    assert actions[-1] == "knowledge_source.key_changed"

    # Neither half of a key, nor another place: that would send this key somewhere else.
    for key in (
        {"password": MARKER},
        {"user": "ann", "password": MARKER, "url": "https://other.example.com/"},
        {"user": "ann", "password": MARKER, "connector": "s3"},
    ):
        resp = client.put(url, json={"key": key})
        assert resp.status_code == 422 and MARKER not in resp.text, resp.text
    assert _held(factory, vault) == [{"user": "bob", "password": "new"}]


def test_a_key_is_changed_in_its_own_workspace_and_for_a_drive_only(
    client_for, factory, monkeypatch
) -> None:
    made = client_for().post("/knowledge/sources", json=_drive("webdav")).json()
    key = {"key": {"user": "eve", "password": "x"}}
    url = f"/knowledge/sources/{made['id']}/key"
    assert client_for(workspace=OTHER_ID).put(url, json=key).status_code == 404
    with factory() as session:
        page = KnowledgeSource(
            workspace_id=WORKSPACE_ID, kind="url", name="P", uri="https://example.com/"
        )
        session.add(page)
        session.commit()
        page_id = page.id
    assert client_for().put(f"/knowledge/sources/{page_id}/key", json=key).status_code == 422


def test_a_key_goes_with_its_source(client_for, factory, vault) -> None:
    client_for().post("/knowledge/sources", json=_drive("webdav"))
    with factory() as session:
        source = session.scalars(select(KnowledgeSource)).one()
    forget_key(source, vault)
    assert _held(factory, vault) == []
    forget_key(source, vault)  # a deletion that is carried on


@pytest.fixture
def answer(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    monkeypatch.setattr(
        "scf_api.security.ssrf.socket.getaddrinfo",
        lambda *_a, **_k: [(2, 1, 6, "", ("93.184.215.14", 0))],
    )

    def set_to(status: int, body: str = "") -> None:
        transport = httpx.MockTransport(
            lambda _request: httpx.Response(status, stream=httpx.ByteStream(body.encode()))
        )
        monkeypatch.setattr("scf_knowledge.fetch._TimedTransport", lambda _clock: transport)

    return set_to


def test_a_check_names_the_first_files_and_keeps_nothing(
    client_for, factory, vault, answer
) -> None:
    names = [f"team/{n:02}.md" for n in range(12)]
    rows = "".join(f"<Contents><Key>{n}</Key></Contents>" for n in ["team/x.exe", *names])
    answer(200, f"<ListBucketResult>{rows}</ListBucketResult>")
    resp = client_for().post("/knowledge/sources/check", json=_drive("s3"))
    assert (resp.status_code, resp.json()) == (200, {"names": names[:10]})
    assert _held(factory, vault) == []
    with factory() as session:
        assert session.scalars(select(KnowledgeSource)).all() == []


@pytest.mark.parametrize("kind", ["webdav", "s3", "notion", "gdrive"])
def test_a_check_says_why_a_place_cannot_be_read(client_for, answer, kind) -> None:
    answer(403, f"no: {MARKER}")
    resp = client_for().post("/knowledge/sources/check", json=_drive(kind))
    assert resp.status_code == 422, resp.text
    # The key of the Google one is not a service account's, which is seen before asking.
    assert ("service account" if kind == "gdrive" else "access was refused") in resp.text
    assert MARKER not in resp.text


def test_a_private_address_is_for_the_operator_to_allow(client_for, monkeypatch) -> None:
    monkeypatch.setattr(
        "scf_api.security.ssrf.socket.getaddrinfo",
        lambda *_a, **_k: [(2, 1, 6, "", ("10.0.0.7", 0))],
    )
    resp = client_for().post("/knowledge/sources/check", json=_drive("webdav"))
    assert resp.status_code == 422
    assert "only the operator can allow" in resp.text
