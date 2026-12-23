"""``/workspace/retention``: off until an admin sets it (#949)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from typing import Any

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
from scf_db.models import AuditLog, User, Workspace, WorkspaceRetention

USER = uuid.uuid4()

pytestmark = pytest.mark.usefixtures("pg_engine")


@pytest.fixture
def factory(pg_engine) -> Iterator[sessionmaker[Session]]:
    Base.metadata.create_all(pg_engine)
    try:
        yield sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)
    finally:
        Base.metadata.drop_all(pg_engine)


@pytest.fixture
def workspace(factory: sessionmaker[Session]) -> uuid.UUID:
    with factory() as session:
        row = Workspace(name="Acme Ltd", slug="acme-949")
        session.add(row)
        session.flush()
        session.add(User(id=USER, workspace_id=row.id, email="test@scf.local", name="T"))
        session.commit()
        return row.id


@pytest.fixture
def client_for(
    factory: sessionmaker[Session],
    workspace: uuid.UUID,
    authenticate_app: Callable[..., FastAPI],
) -> Callable[..., TestClient]:
    def _make(role: UserRole = UserRole.ADMIN) -> TestClient:
        app = create_app()
        authenticate_app(
            app,
            Principal(
                user_id=USER,
                workspace_id=workspace,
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


PATH = "/workspace/retention"
OFF = {"run_log_days": None, "index_days": None}


def test_it_is_off_until_an_admin_sets_it(client_for: Any, factory: Any) -> None:
    client = client_for()
    assert client.get(PATH).json() == {**OFF, "workspace_name": "Acme Ltd"}
    wanted = {"run_log_days": 90, "index_days": None}
    assert client.put(PATH, json=wanted).json() == wanted
    assert client.get(PATH).json() == {**wanted, "workspace_name": "Acme Ltd"}
    assert client.put(PATH, json=OFF).json() == OFF
    with factory() as session:
        assert len(session.scalars(select(WorkspaceRetention)).all()) == 1
        entries = session.scalars(select(AuditLog).order_by(AuditLog.seq)).all()
    assert [e.details for e in entries] == [
        {"before": OFF, "after": wanted},
        {"before": wanted, "after": OFF},
    ]


@pytest.mark.parametrize(
    "body",
    [{}, {"run_log_days": 90}, {**OFF, "run_log_days": 0}, {**OFF, "index_days": -1}],
)
def test_a_setting_that_leaves_something_out_or_keeps_nothing_is_refused(
    client_for: Any, body: dict[str, Any]
) -> None:
    assert client_for().put(PATH, json=body).status_code == 422


def test_only_an_admin_may(client_for: Any) -> None:
    for role in (UserRole.MEMBER, UserRole.VIEWER, UserRole.AGENT_RUNNER):
        assert client_for(role).get(PATH).status_code == 403
        assert client_for(role).put(PATH, json=OFF).status_code == 403
