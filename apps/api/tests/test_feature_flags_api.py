"""Workspace feature flags over the API (#225).

Criteria 1, 2, 5 and 6: create, read, update and archive in the caller's workspace
with the write and read permissions; only a key, a state, a rollout and a change;
the stale report; an audit entry with the actor and both states for every change.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import AuditLog, FeatureFlag, Workspace

WS = uuid.UUID("00000000-0000-0000-0000-000000000225")
WS2 = uuid.UUID("00000000-0000-0000-0000-000000000226")
CHANGE = {"repository": "acme/app", "commit": "a" * 40}


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sf() as s:
        for ws in (WS, WS2):
            s.add(Workspace(id=ws, name=str(ws), slug=str(ws)))
        s.commit()
    yield sf
    engine.dispose()


def _person(role: UserRole = UserRole.MEMBER, workspace_id: uuid.UUID = WS) -> Principal:
    return Principal(
        user_id=uuid.uuid4(), workspace_id=workspace_id, role=role, auth_method="session_jwt"
    )


@pytest.fixture
def client_as(factory: sessionmaker[Session]) -> Callable[[Principal], TestClient]:
    app = create_app()

    def _get_db() -> Iterator[Session]:
        with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db

    def _client(principal: Principal) -> TestClient:
        app.dependency_overrides[get_current_principal] = lambda: principal
        return TestClient(app)

    return _client


def _create(client: TestClient, key: str = "new-checkout", **body: object) -> dict:
    response = client.post("/flags", json={"key": key, **body})
    assert response.status_code == 201, response.text
    return response.json()


# --------------------------------------------------------------------------- #
# Criterion 1: CRUD and archive, by permission, in the caller's workspace      #
# --------------------------------------------------------------------------- #


def test_a_flag_is_created_read_updated_and_archived(
    client_as: Callable[[Principal], TestClient],
) -> None:
    client = client_as(_person())

    flag = _create(client, rollout_percent=25, change=CHANGE)
    assert (flag["enabled"], flag["rollout_percent"], flag["change"]) == (False, 25, CHANGE)

    assert client.get(f"/flags/{flag['id']}").json()["key"] == "new-checkout"
    updated = client.patch(f"/flags/{flag['id']}", json={"enabled": True}).json()
    assert (updated["enabled"], updated["rollout_percent"]) == (True, 25)

    archived = client.post(f"/flags/{flag['id']}/archive").json()
    assert archived["archived_at"] is not None
    assert client.get("/flags").json() == []
    assert len(client.get("/flags", params={"include_archived": True}).json()) == 1
    assert client.patch(f"/flags/{flag['id']}", json={"enabled": False}).status_code == 409


def test_a_duplicate_key_is_refused(client_as: Callable[[Principal], TestClient]) -> None:
    client = client_as(_person())
    _create(client)

    assert client.post("/flags", json={"key": "new-checkout"}).status_code == 409


def test_a_reader_reads_but_cannot_change_a_flag(
    client_as: Callable[[Principal], TestClient],
) -> None:
    flag = _create(client_as(_person()))
    reader = client_as(_person(UserRole.VIEWER))

    assert reader.get(f"/flags/{flag['id']}").status_code == 200
    assert reader.get("/flags").status_code == 200
    assert reader.get("/flags/stale").status_code == 200
    assert reader.post("/flags", json={"key": "other"}).status_code == 403
    assert reader.patch(f"/flags/{flag['id']}", json={"enabled": True}).status_code == 403
    assert reader.post(f"/flags/{flag['id']}/archive").status_code == 403


def test_another_workspaces_flag_is_never_returned(
    client_as: Callable[[Principal], TestClient],
) -> None:
    flag = _create(client_as(_person()))
    other = client_as(_person(UserRole.ADMIN, workspace_id=WS2))

    assert other.get(f"/flags/{flag['id']}").status_code == 404
    assert other.patch(f"/flags/{flag['id']}", json={"enabled": True}).status_code == 404
    assert other.post(f"/flags/{flag['id']}/archive").status_code == 404
    assert other.get("/flags", params={"include_archived": True}).json() == []
    assert other.get("/flags/stale", params={"days": 1}).json() == []


# --------------------------------------------------------------------------- #
# Criterion 2: a key, a state, a rollout and a change, nothing else            #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "body",
    [
        {"key": "f", "value": {"color": "blue"}},
        {"key": "f", "payload": "x"},
        {"key": "f", "variants": ["a", "b"]},
        {"key": "f", "change": {**CHANGE, "config": {"x": 1}}},
        {"key": "f", "rollout_percent": 101},
    ],
    ids=["value", "payload", "variants", "change-extra", "rollout-over-100"],
)
def test_any_other_value_is_refused_with_422(
    client_as: Callable[[Principal], TestClient], body: dict
) -> None:
    assert client_as(_person()).post("/flags", json=body).status_code == 422


def test_an_update_carrying_a_value_is_refused_with_422(
    client_as: Callable[[Principal], TestClient],
) -> None:
    client = client_as(_person())
    flag = _create(client)

    response = client.patch(f"/flags/{flag['id']}", json={"value": "on-for-vips"})

    assert response.status_code == 422


# --------------------------------------------------------------------------- #
# Criterion 5: the stale report                                                #
# --------------------------------------------------------------------------- #


def _age(factory: sessionmaker[Session], flag_id: str, days: float) -> None:
    with factory() as s:
        flag = s.get(FeatureFlag, uuid.UUID(flag_id))
        assert flag is not None
        flag.state_changed_at = datetime.now(UTC) - timedelta(days=days)
        s.commit()


def test_the_stale_list_holds_flags_unchanged_past_the_threshold(
    client_as: Callable[[Principal], TestClient], factory: sessionmaker[Session]
) -> None:
    client = client_as(_person())
    old = _create(client, "old")
    recent = _create(client, "recent")
    turned = _create(client, "turned")
    _age(factory, old["id"], 31)
    _age(factory, recent["id"], 29)
    _age(factory, turned["id"], 40)
    client.patch(f"/flags/{turned['id']}", json={"rollout_percent": 10})

    stale = {f["key"] for f in client.get("/flags/stale").json()}
    assert stale == {"old"}  # the default threshold is 30 days

    stale_at_10 = {f["key"] for f in client.get("/flags/stale", params={"days": 10}).json()}
    assert stale_at_10 == {"old", "recent"}


def test_rebinding_a_change_is_not_a_state_change(
    client_as: Callable[[Principal], TestClient], factory: sessionmaker[Session]
) -> None:
    client = client_as(_person())
    flag = _create(client)
    _age(factory, flag["id"], 60)

    client.patch(f"/flags/{flag['id']}", json={"change": CHANGE})

    assert [f["key"] for f in client.get("/flags/stale").json()] == ["new-checkout"]


# --------------------------------------------------------------------------- #
# Criterion 6: every change is audited with the actor and both states          #
# --------------------------------------------------------------------------- #


def test_every_flag_change_is_audited_with_actor_and_states(
    client_as: Callable[[Principal], TestClient], factory: sessionmaker[Session]
) -> None:
    person = _person()
    client = client_as(person)
    flag = _create(client)
    client.patch(f"/flags/{flag['id']}", json={"enabled": True, "rollout_percent": 5})
    client.post(f"/flags/{flag['id']}/archive")

    with factory() as s:
        rows = s.scalars(
            select(AuditLog)
            .where(AuditLog.target_id == uuid.UUID(flag["id"]))
            .order_by(AuditLog.seq)
        ).all()

    assert [r.action for r in rows] == [
        "feature_flag.created",
        "feature_flag.updated",
        "feature_flag.archived",
    ]
    assert {r.actor_id for r in rows} == {person.user_id}
    created, updated, archived = rows
    assert created.before is None and created.after["enabled"] is False
    assert (updated.before["enabled"], updated.before["rollout_percent"]) == (False, 100)
    assert (updated.after["enabled"], updated.after["rollout_percent"]) == (True, 5)
    assert (archived.before["archived"], archived.after["archived"]) == (False, True)
