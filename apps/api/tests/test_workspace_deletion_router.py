"""``POST /workspace/deletion``: an admin, who types the workspace's name (#949)."""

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
from scf_api.routers.workspace_deletion import get_enqueue
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import AuditLog, KnowledgeSource, KnowledgeSyncRun, Workspace
from scf_db.models.enums import KnowledgeSourceKind, RunStatus, SyncMode

pytestmark = pytest.mark.usefixtures("pg_engine")

PATH = "/workspace/deletion"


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
        session.commit()
        return row.id


@pytest.fixture
def queued() -> list[uuid.UUID]:
    return []


@pytest.fixture
def client_for(
    factory: sessionmaker[Session],
    workspace: uuid.UUID,
    authenticate_app: Callable[..., FastAPI],
    queued: list[uuid.UUID],
) -> Callable[..., TestClient]:
    def _make(role: UserRole = UserRole.ADMIN) -> TestClient:
        app = create_app()
        authenticate_app(
            app,
            Principal(
                user_id=uuid.uuid4(),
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
        app.dependency_overrides[get_enqueue] = lambda: lambda ws, *_: queued.append(ws)
        return TestClient(app)

    return _make


def _audited(factory: sessionmaker[Session], workspace: uuid.UUID) -> list[tuple[str, Any]]:
    # Of this workspace: an earlier test file may have left its own rows.
    mine = select(AuditLog).where(AuditLog.workspace_id == workspace)
    with factory() as session:
        return [(r.action, r.actor_label) for r in session.scalars(mine)]


def test_the_typed_name_queues_it_and_is_audited(
    client_for: Any, workspace: uuid.UUID, queued: list[uuid.UUID], factory: Any
) -> None:
    client = client_for()
    for name in ("", "acme ltd", "Acme Ltd ", "acme-949"):
        assert client.post(PATH, json={"confirm_name": name}).status_code == 422
    assert client.post(PATH, json={}).status_code == 422
    assert queued == [] and _audited(factory, workspace) == []

    assert client.post(PATH, json={"confirm_name": "Acme Ltd"}).status_code == 202
    assert queued == [workspace]
    assert _audited(factory, workspace) == [("workspace.deletion_requested", "user:test@scf.local")]


def test_only_an_admin_may(client_for: Any, queued: list[uuid.UUID]) -> None:
    for role in (UserRole.MEMBER, UserRole.VIEWER, UserRole.AGENT_RUNNER):
        refused = client_for(role).post(PATH, json={"confirm_name": "Acme Ltd"})
        assert refused.status_code == 403
    assert queued == []


def test_unfinished_work_must_stop_first(
    client_for: Any, workspace: uuid.UUID, queued: list[uuid.UUID], factory: Any
) -> None:
    with factory() as session:
        source = KnowledgeSource(
            workspace_id=workspace, name="s", uri="x", kind=KnowledgeSourceKind.REPO
        )
        session.add(source)
        session.flush()
        session.add(
            KnowledgeSyncRun(
                workspace_id=workspace,
                knowledge_source_id=source.id,
                mode=SyncMode.FULL,
                status=RunStatus.RUNNING,
            )
        )
        session.commit()
    refused = client_for().post(PATH, json={"confirm_name": "Acme Ltd"})
    assert refused.status_code == 409 and refused.json()["detail"]["knowledge_syncs"] == 1
    assert queued == []
