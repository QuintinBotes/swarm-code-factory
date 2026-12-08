"""``GET`` / ``PUT /integration/slack/digest``: the daily digest setting (#395, criterion 1)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal
from scf_api.main import create_app
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import AuditLog, SlackDigestSetting, User, Workspace

pytestmark = pytest.mark.usefixtures("pg_engine")

BODY = {
    "enabled": True,
    "channel": "#factory",
    "local_time": "09:00",
    "timezone": "Europe/Amsterdam",
}


@pytest.fixture
def factory(pg_engine) -> Iterator[sessionmaker[Session]]:
    Base.metadata.create_all(pg_engine)
    try:
        yield sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)
    finally:
        Base.metadata.drop_all(pg_engine)


@pytest.fixture
def client_for(
    factory: sessionmaker[Session], authenticate_app: Callable[..., FastAPI]
) -> Callable[..., TestClient]:
    def _make(role: UserRole, workspace_id: uuid.UUID) -> TestClient:
        with factory() as session:
            # The audit entry names its actor, so the caller is a real person.
            user = User(workspace_id=workspace_id, email=f"{uuid.uuid4().hex}@x.test", role=role)
            session.add(user)
            session.commit()
        app = create_app()
        authenticate_app(
            app,
            Principal(
                user_id=user.id,
                workspace_id=workspace_id,
                role=role,
                email="test@forge.local",
                auth_method="test",
                scopes=["*"],
            ),
        )

        def _get_db() -> Iterator[Session]:
            with factory() as session:
                yield session

        app.dependency_overrides[get_db] = _get_db
        return TestClient(app)

    return _make


@pytest.fixture
def workspaces(factory: sessionmaker[Session]) -> tuple[uuid.UUID, uuid.UUID]:
    with factory() as session:
        ours, theirs = Workspace(name="A", slug="a-395"), Workspace(name="B", slug="b-395")
        session.add_all([ours, theirs])
        session.commit()
        return ours.id, theirs.id


def test_an_admin_sets_the_digest_and_a_member_reads_it(client_for, workspaces) -> None:
    ours, _ = workspaces
    assert client_for(UserRole.MEMBER, ours).get("/integration/slack/digest").status_code == 404

    put = client_for(UserRole.ADMIN, ours).put("/integration/slack/digest", json=BODY)
    assert put.status_code == 200
    assert put.json() == BODY | {"workspace_id": str(ours)}

    got = client_for(UserRole.MEMBER, ours).get("/integration/slack/digest")
    assert got.status_code == 200
    assert got.json() == put.json()

    changed = client_for(UserRole.ADMIN, ours).put(
        "/integration/slack/digest", json=BODY | {"enabled": False, "local_time": "17:30"}
    )
    assert changed.json()["enabled"] is False
    assert changed.json()["local_time"] == "17:30"


def test_only_an_admin_may_change_it(client_for, workspaces, factory) -> None:
    ours, _ = workspaces
    for role in (UserRole.MEMBER, UserRole.VIEWER):
        assert client_for(role, ours).put("/integration/slack/digest", json=BODY).status_code == 403
    with factory() as session:
        assert session.scalars(select(SlackDigestSetting)).all() == []


def test_every_change_is_audited(client_for, workspaces, factory) -> None:
    ours, _ = workspaces
    client_for(UserRole.ADMIN, ours).put("/integration/slack/digest", json=BODY)

    with factory() as session:
        entries = session.scalars(
            select(AuditLog).where(AuditLog.action == "integration.slack_digest.updated")
        ).all()
    assert [e.workspace_id for e in entries] == [ours]
    assert entries[0].details["channel"] == "#factory"


def test_a_bad_time_zone_or_time_is_refused(client_for, workspaces) -> None:
    ours, _ = workspaces
    admin = client_for(UserRole.ADMIN, ours)
    assert (
        admin.put("/integration/slack/digest", json=BODY | {"timezone": "Nowhere/City"}).status_code
        == 422
    )
    assert (
        admin.put("/integration/slack/digest", json=BODY | {"local_time": "25:00"}).status_code
        == 422
    )


def test_one_workspace_never_sees_another_s_setting(client_for, workspaces) -> None:
    ours, theirs = workspaces
    client_for(UserRole.ADMIN, ours).put("/integration/slack/digest", json=BODY)
    assert client_for(UserRole.ADMIN, theirs).get("/integration/slack/digest").status_code == 404
