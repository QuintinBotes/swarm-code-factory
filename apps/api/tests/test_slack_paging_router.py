"""``GET`` / ``PUT /integration/slack/paging``: where pages go (#625, criterion 2)."""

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
from scf_db.models import AuditLog, PagingSetting, User, Workspace

pytestmark = pytest.mark.usefixtures("pg_engine")

PATH = "/integration/slack/paging"
BODY = {"enabled": True, "channel": "#oncall"}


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
                email="test@scf.local",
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
def workspace(factory: sessionmaker[Session]) -> uuid.UUID:
    with factory() as session:
        row = Workspace(name="A", slug="a-625")
        session.add(row)
        session.commit()
        return row.id


def test_an_admin_sets_where_pages_go_and_it_is_audited(
    client_for: Callable[..., TestClient], workspace: uuid.UUID, factory: sessionmaker[Session]
) -> None:
    admin, member = client_for(UserRole.ADMIN, workspace), client_for(UserRole.MEMBER, workspace)
    assert member.get(PATH).status_code == 404

    put = admin.put(PATH, json=BODY)
    assert (put.status_code, put.json()) == (200, BODY | {"workspace_id": str(workspace)})
    assert member.get(PATH).json() == put.json()
    assert admin.put(PATH, json=BODY | {"enabled": False}).json()["enabled"] is False

    with factory() as session:
        audited = session.scalars(
            select(AuditLog.details)
            .where(AuditLog.action == "integration.slack_paging.updated")
            .order_by(AuditLog.seq)
        ).all()
    assert [d["enabled"] for d in audited] == [True, False]


def test_only_an_admin_may_and_only_to_a_channel(
    client_for: Callable[..., TestClient], workspace: uuid.UUID, factory: sessionmaker[Session]
) -> None:
    for role in (UserRole.MEMBER, UserRole.VIEWER):
        assert client_for(role, workspace).put(PATH, json=BODY).status_code == 403
    spaced = BODY | {"channel": "two words"}
    assert client_for(UserRole.ADMIN, workspace).put(PATH, json=spaced).status_code == 422
    with factory() as session:
        assert session.scalars(select(PagingSetting)).all() == []
