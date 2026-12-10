"""Changing the world model's vocabulary over REST (#754), on Postgres."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import AuditLog, User, Workspace

WS = uuid.uuid4()
MEMBER = uuid.uuid4()


@pytest.fixture
def factory(pg_engine: Engine) -> Iterator[sessionmaker[Session]]:
    Base.metadata.create_all(pg_engine)
    sf = sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)
    with sf() as session:
        session.merge(Workspace(id=WS, name="PG", slug=f"pg-{WS.hex[:8]}"))
        session.flush()
        session.merge(User(id=MEMBER, workspace_id=WS, email="ada@acme.test"))
        session.commit()
    yield sf


def _client(factory: sessionmaker[Session], role: UserRole = UserRole.MEMBER) -> TestClient:
    app = create_app()

    def _get_db() -> Iterator[Session]:
        with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=MEMBER, workspace_id=WS, role=role, auth_method="session_jwt", scopes=["*"]
    )
    return TestClient(app)


def _kind(client: TestClient, key: str, **rest: object) -> dict:
    resp = client.post("/world/ontology/classes", json={"key": key, "label": key, **rest})
    assert resp.status_code == 201, resp.text
    return resp.json()


def _relation(client: TestClient, key: str, **rest: object) -> dict:
    body = {"key": key, "label": key, "kind": "state", **rest}
    resp = client.post("/world/ontology/relations", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_every_change_is_made_and_kept_in_the_audit_record(
    factory: sessionmaker[Session],
) -> None:
    client = _client(factory)
    _kind(client, "thing")
    firm = _kind(client, "firm", parent_key="thing")  # as clients sent it before
    assert (firm["parent_keys"], firm["parent_key"]) == (["thing"], "thing")
    _kind(client, "org")
    led_by = _relation(client, "led_by", range_class="value")
    run_by = _relation(client, "run_by", range_class="value", domain_class="firm")
    resp = client.post(
        "/world/facts",
        json={
            "subject": "Acme",
            "subject_type": "firm",
            "phrase": "run by",
            "predicate_key": "run_by",
            "value": "Ada",
        },
    )
    assert resp.status_code == 201, resp.text

    changed = client.put(
        "/world/ontology/classes/firm", json={"label": "Firm", "parent_keys": ["thing", "org"]}
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["parent_keys"] == ["thing", "org"]
    loop = client.put("/world/ontology/classes/org", json={"label": "o", "parent_keys": ["firm"]})
    assert loop.status_code == 422
    renamed = client.put(
        "/world/ontology/relations/led_by",
        json={"label": "led by", "kind": "state", "range_class": "value"},
    )
    assert renamed.status_code == 200, renamed.text

    for path, why in (
        ("classes/firm", "2 facts about 1 things, and named by run_by"),
        ("relations/run_by", "1 facts"),
    ):
        refused = client.delete(f"/world/ontology/{path}")
        assert refused.status_code == 409
        assert why in refused.json()["detail"]
    resp = client.delete("/world/ontology/relations/run_by", params={"replace_with": "led_by"})
    assert resp.status_code == 204, resp.text
    resp = client.delete("/world/ontology/classes/firm", params={"replace_with": "org"})
    assert resp.status_code == 204, resp.text
    assert client.delete("/world/ontology/classes/firm").status_code == 404

    kinds = client.get("/world/ontology/classes").json()["items"]
    assert [kind["key"] for kind in kinds] == ["org", "thing"]
    facts = client.get("/world/facts").json()["items"]
    assert {fact["predicate_key"] for fact in facts} == {"known_as", "led_by"}
    [entity] = client.get("/world/entities", params={"type": "org"}).json()["items"]
    assert entity["label"] == "Acme"

    with factory() as session:
        entries = session.scalars(
            select(AuditLog).where(AuditLog.workspace_id == WS, AuditLog.actor_id == MEMBER)
        ).all()
    logged = {(e.action, e.details.get("key")): e.details for e in entries}
    assert logged[("world.class_created", "firm")]["new"] == firm
    update = logged[("world.class_updated", "firm")]
    assert (update["old"], update["new"]) == (firm, changed.json())
    update = logged[("world.relation_updated", "led_by")]
    assert (update["old"], update["new"]) == (led_by, renamed.json())
    removal = logged[("world.relation_deleted", "run_by")]
    assert (removal["old"], removal["replaced_by"], removal["moved"]) == (run_by, "led_by", 1)
    removal = logged[("world.class_deleted", "firm")]
    assert (removal["old"], removal["replaced_by"], removal["moved"]) == (changed.json(), "org", 1)


def test_check_reports_what_is_wrong(factory: sessionmaker[Session]) -> None:
    client = _client(factory, UserRole.VIEWER)
    writer = _client(factory)
    _kind(writer, "checked_kind")
    _relation(writer, "checked_rel", transitive=True, functional=True)
    items = client.get("/world/ontology/check").json()["items"]
    found = {(item["problem"], item["entry"], item["key"]) for item in items}
    assert found >= {
        ("unused", "class", "checked_kind"),
        ("unused", "relation", "checked_rel"),
        ("contradiction", "relation", "checked_rel"),
    }
    assert all(item["detail"] for item in items)


def test_a_viewer_changes_nothing(factory: sessionmaker[Session]) -> None:
    client = _client(factory, UserRole.VIEWER)
    relation = {"label": "x", "kind": "state"}
    for path, body in (("classes/any", {"label": "x"}), ("relations/any", relation)):
        assert client.put(f"/world/ontology/{path}", json=body).status_code == 403
        assert client.delete(f"/world/ontology/{path}").status_code == 403
