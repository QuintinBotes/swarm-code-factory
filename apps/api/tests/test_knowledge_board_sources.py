"""A connected GitLab or Jira board as a knowledge source (#780)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.deps import Principal
from scf_api.main import create_app
from scf_api.routers import knowledge as knowledge_router
from scf_api.routers.knowledge import get_knowledge_session_factory
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import KnowledgeSource, PMConnection, Project, Workspace
from scf_db.session import create_session_factory

#: Mirrors ``conftest.py``'s test workspace.
WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
OTHER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")


@pytest.fixture
def factory() -> sessionmaker[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)
    with sf() as session:
        for workspace, slug in ((WORKSPACE_ID, "mine"), (OTHER_ID, "other")):
            session.add(Workspace(id=workspace, name=slug, slug=slug))
            session.add(Project(id=workspace, workspace_id=workspace, name="P", key="P"))
        session.commit()
    return sf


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
    authenticate_app: Callable[..., FastAPI],
    started: list[str],
) -> Callable[..., TestClient]:
    def make(role: UserRole = UserRole.ADMIN) -> TestClient:
        principal = Principal(user_id=uuid.uuid4(), workspace_id=WORKSPACE_ID, role=role)
        app = authenticate_app(create_app(), principal)
        app.dependency_overrides[get_knowledge_session_factory] = lambda: factory
        return TestClient(app)

    return make


def _board(factory: sessionmaker[Session], **fields: Any) -> dict[str, Any]:
    values = {
        "workspace_id": WORKSPACE_ID,
        "provider": "gitlab",
        "external_project_key": "acme/eng",
        "status": "connected",
        **fields,
    }
    with factory() as session:
        row = PMConnection(
            project_id=values["workspace_id"],
            name="Platform",
            external_project_id=values["external_project_key"],
            auth_type="api_token",
            credential_ref="vault-reference",
            **values,
        )
        session.add(row)
        session.commit()
        return {"pm_connection_id": str(row.id)}


def test_an_admin_adds_a_board_once_and_its_first_sync_starts(
    client_for, factory, started: list[str]
) -> None:
    client = client_for()
    body = _board(factory)

    made = client.post("/knowledge/sources", json={**body, "refresh_minutes": 60})

    assert made.status_code == 201, made.text
    source = made.json()
    assert (source["name"], source["uri"]) == ("Platform issues", "https://gitlab.com/acme/eng")
    assert (source["tracker"], source["syncable"]) == ("gitlab", True)
    assert source["next_refresh_at"] is not None
    assert "vault-reference" not in made.text
    assert started == [source["id"]]
    assert client.get(f"/knowledge/sources/{source['id']}/sync").json()["status"] == "pending"
    assert client.post("/knowledge/sources", json=body).status_code == 409
    assert client.post("/knowledge/sync", json={"source_id": source["id"]}).status_code == 409


def test_a_jira_board_is_shown_by_its_own_address(client_for, factory) -> None:
    body = _board(
        factory,
        provider="jira",
        external_project_key="ENG",
        external_base_url="https://acme.example.com",
    )
    made = client_for().post("/knowledge/sources", json=body).json()
    assert (made["tracker"], made["uri"]) == ("jira", "https://acme.example.com/ENG")


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({"workspace_id": OTHER_ID}, 404),
        ({"status": "disabled"}, 404),
        ({"provider": "trello"}, 422),
    ],
)
def test_no_other_board_is_read(client_for, factory, fields: dict[str, Any], status: int) -> None:
    resp = client_for().post("/knowledge/sources", json=_board(factory, **fields))
    assert resp.status_code == status, resp.text
    with factory() as session:
        assert session.scalars(select(KnowledgeSource)).all() == []


def test_only_an_admin_adds_a_board(client_for, factory) -> None:
    resp = client_for(UserRole.MEMBER).post("/knowledge/sources", json=_board(factory))
    assert resp.status_code == 403
