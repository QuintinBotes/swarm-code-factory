"""Web pages and feeds as sources, and how often a source is read again (#778)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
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
from scf_api.settings import get_settings
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import AuditLog, KnowledgeSource, KnowledgeSyncRun, Workspace
from scf_db.models.enums import KnowledgeSourceKind, RunStatus
from scf_db.session import create_session_factory
from scf_knowledge.text import is_instruction_path

#: Mirrors ``conftest.py``'s test workspace.
WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
OTHER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
PAGE = "https://docs.example.com/guide?v=2"

Jobs = list[tuple[str, dict[str, Any]]]


@pytest.fixture
def factory() -> sessionmaker[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf = create_session_factory(engine)
    with sf() as session:
        session.add(Workspace(id=WORKSPACE_ID, name="Mine", slug="mine"))
        session.add(Workspace(id=OTHER_ID, name="Other", slug="other"))
        session.commit()
    return sf


@pytest.fixture
def jobs(monkeypatch: pytest.MonkeyPatch) -> Jobs:
    made: Jobs = []
    monkeypatch.setattr(
        knowledge_router,
        "enqueue_connector_sync",
        lambda source_id, sync_run_id: made.append((source_id, {"sync_run_id": sync_run_id})),
    )
    monkeypatch.setattr(
        knowledge_router, "enqueue_source_sync", lambda sid, **kw: made.append((sid, kw))
    )
    monkeypatch.setattr(
        knowledge_router,
        "is_public_host",
        lambda host: host == "example.com" or host.endswith(".example.com"),
    )
    return made


@pytest.fixture
def client(
    factory: sessionmaker[Session],
    authenticate_app: Callable[..., FastAPI],
    tmp_path: Path,
    jobs: Jobs,
) -> Iterator[TestClient]:
    with _client(factory, authenticate_app, tmp_path) as c:
        yield c


def _client(
    factory: sessionmaker[Session],
    authenticate_app: Callable[..., FastAPI],
    sync_root: Path,
    principal: Principal | None = None,
) -> TestClient:
    app = authenticate_app(create_app(), principal)
    app.dependency_overrides[get_knowledge_session_factory] = lambda: factory
    settings = get_settings().model_copy(update={"knowledge_sync_root": str(sync_root)})
    app.dependency_overrides[get_settings] = lambda: settings
    return TestClient(app)


def _repo(factory: sessionmaker[Session], **values: Any) -> uuid.UUID:
    with factory() as session:
        row = KnowledgeSource(
            workspace_id=WORKSPACE_ID,
            kind=KnowledgeSourceKind.REPO,
            name="repo",
            uri="git.example.com/o/r",
            config={},
            **values,
        )
        session.add(row)
        session.commit()
        return row.id


def _finish(factory: sessionmaker[Session], status: RunStatus, error: str | None = None) -> None:
    with factory() as session:
        for run in session.scalars(select(KnowledgeSyncRun)):
            run.status, run.error = status, error
        session.commit()


@pytest.mark.parametrize("kind", ["page", "feed", "json_feed"])
def test_a_web_address_becomes_a_source_and_is_read_at_once(
    client: TestClient, factory: sessionmaker[Session], jobs: Jobs, kind: str
) -> None:
    body = {"url": f"{PAGE}#install", "format": kind, "refresh_minutes": 1440}
    made = client.post("/knowledge/sources", json=body)

    assert made.status_code == 201, made.text
    source = made.json()
    assert (source["kind"], source["web_format"], source["syncable"]) == ("url", kind, True)
    # The query may hold a feed's key, so it is kept for the worker and shown nowhere.
    assert "v=2" not in made.text
    assert (source["uri"], source["name"]) == (
        "https://docs.example.com/guide",
        "docs.example.com/guide",
    )
    assert (source["refresh_minutes"], source["failures"]) == (1440, 0)
    assert source["next_refresh_at"] is not None
    with factory() as session:
        assert session.scalars(select(KnowledgeSource)).one().uri == PAGE
        run = session.scalars(select(KnowledgeSyncRun)).one()
        assert (run.status, run.workspace_id) == (RunStatus.PENDING, WORKSPACE_ID)
        assert jobs == [(source["id"], {"sync_run_id": str(run.id)})]

    # The same address again, and a sync while the first still runs, are refused.
    assert client.post("/knowledge/sources", json=body).status_code == 409
    assert client.post("/knowledge/sync", json={"source_id": source["id"]}).status_code == 409

    # The source says why its last sync failed, and the button starts another.
    _finish(factory, RunStatus.FAILED, "The server said 503")
    listed = client.get("/knowledge/sources").json()[0]
    assert (listed["sync_status"], listed["sync_error"]) == ("failed", "The server said 503")
    again = client.post("/knowledge/sync", json={"source_id": source["id"]})
    assert again.status_code == 202, again.text
    assert jobs[-1] == (source["id"], {"sync_run_id": again.json()["sync_run_id"]})


@pytest.mark.parametrize(
    "body",
    [
        {"url": "http://10.0.0.8/"},
        {"url": "http://localhost/x"},
        {"url": "ftp://docs.example.com/x"},
        {"url": "docs.example.com"},
        {"url": "http://[bad/"},
        {"url": "https://marker-word@docs.example.com/"},
        {"url": PAGE, "format": "other"},
        {"url": PAGE, "refresh_minutes": 5},
        {"url": PAGE, "root": "x"},
        {"root": "x", "refresh_minutes": 60},
        {},
    ],
)
def test_an_address_that_is_not_read_is_refused(
    client: TestClient, factory: sessionmaker[Session], jobs: Jobs, body: dict[str, Any]
) -> None:
    refused = client.post("/knowledge/sources", json=body)
    assert refused.status_code == 422
    if "marker-word" in body.get("url", ""):
        assert "marker-word" not in refused.text
    with factory() as session:
        assert session.scalars(select(KnowledgeSource)).all() == []
    assert jobs == []


def test_a_source_stays_when_its_first_sync_could_not_be_queued(
    client: TestClient, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(*_: Any) -> None:
        raise ConnectionError("broker is down")

    monkeypatch.setattr(knowledge_router, "enqueue_connector_sync", down)
    assert client.post("/knowledge/sources", json={"url": PAGE}).status_code == 201
    assert client.get("/knowledge/sources").json()[0]["sync_status"] == "failed"


def test_how_often_a_source_is_read_can_be_changed_and_stopped(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    source_id = client.post("/knowledge/sources", json={"url": PAGE}).json()["id"]
    url = f"/knowledge/sources/{source_id}"

    changed = client.patch(url, json={"refresh_minutes": 60})
    assert changed.status_code == 200, changed.text
    assert changed.json()["refresh_minutes"] == 60
    with factory() as session:
        wait = session.get_one(KnowledgeSource, uuid.UUID(source_id)).next_refresh_at
        assert wait is not None
        left = wait.replace(tzinfo=UTC) - datetime.now(UTC)
        assert timedelta(minutes=55) < left <= timedelta(minutes=60)
        audit = session.scalars(
            select(AuditLog).where(AuditLog.action == "knowledge_source.refresh_changed")
        ).one()
        assert audit.after == {"refresh_minutes": 60}

    stopped = client.patch(url, json={"refresh_minutes": None}).json()
    assert (stopped["refresh_minutes"], stopped["next_refresh_at"]) == (None, None)
    assert client.patch(url, json={"refresh_minutes": 7}).status_code == 422
    assert client.patch(url, json={}).status_code == 422


def test_a_source_that_is_overdue_is_due_now_and_not_in_the_past(
    client: TestClient, factory: sessionmaker[Session], tmp_path: Path
) -> None:
    (tmp_path / str(WORKSPACE_ID) / "r").mkdir(parents=True)
    source_id = _repo(factory, last_synced_at=datetime.now(UTC) - timedelta(days=30))
    with factory() as session:
        session.get_one(KnowledgeSource, source_id).config = {"last_sync": {"root": "r"}}
        session.commit()
    before = datetime.now(UTC)
    changed = client.patch(f"/knowledge/sources/{source_id}", json={"refresh_minutes": 1440})
    assert changed.status_code == 200, changed.text
    assert datetime.fromisoformat(changed.json()["next_refresh_at"]) >= before


def test_a_repository_is_refreshed_from_the_checkout_it_was_synced_from(
    client: TestClient, factory: sessionmaker[Session], jobs: Jobs, tmp_path: Path
) -> None:
    source_id = _repo(factory)
    url = f"/knowledge/sources/{source_id}"
    # Never synced: nothing says where its files are.
    assert client.patch(url, json={"refresh_minutes": 60}).status_code == 422
    assert client.get("/knowledge/sources").json()[0]["syncable"] is False

    checkout = tmp_path / str(WORKSPACE_ID) / "checkout"
    checkout.mkdir(parents=True)
    body = {"source_id": str(source_id), "root": "checkout", "prune": False}
    assert client.post("/knowledge/sync", json=body).status_code == 202
    _finish(factory, RunStatus.SUCCEEDED)

    assert client.get("/knowledge/sources").json()[0]["syncable"] is True
    assert client.patch(url, json={"refresh_minutes": 60}).status_code == 200
    assert client.post("/knowledge/sync", json={"source_id": str(source_id)}).status_code == 202
    assert jobs[-1][1]["root"] == str(checkout.resolve())


def test_only_an_admin_of_the_workspace_changes_when_a_source_is_read(
    factory: sessionmaker[Session],
    client: TestClient,
    authenticate_app: Callable[..., FastAPI],
    tmp_path: Path,
) -> None:
    source_id = client.post("/knowledge/sources", json={"url": PAGE}).json()["id"]
    url = f"/knowledge/sources/{source_id}"
    viewer = Principal(user_id=uuid.uuid4(), workspace_id=WORKSPACE_ID, role=UserRole.VIEWER)
    other = Principal(user_id=uuid.uuid4(), workspace_id=OTHER_ID, role=UserRole.ADMIN)
    with _client(factory, authenticate_app, tmp_path, viewer) as c:
        assert c.patch(url, json={"refresh_minutes": 60}).status_code == 403
        assert c.post("/knowledge/sources", json={"url": PAGE}).status_code == 403
    member = Principal(user_id=uuid.uuid4(), workspace_id=WORKSPACE_ID, role=UserRole.MEMBER)
    with _client(factory, authenticate_app, tmp_path, member) as c:
        assert c.patch(url, json={"refresh_minutes": 60}).status_code == 403
    with _client(factory, authenticate_app, tmp_path, other) as c:
        assert c.patch(url, json={"refresh_minutes": 60}).status_code == 404
        # Another workspace may read the same address.
        assert c.post("/knowledge/sources", json={"url": PAGE}).status_code == 201


def test_a_web_page_is_never_an_instruction_file() -> None:
    assert is_instruction_path("docs/AGENTS.md")
    assert not is_instruction_path("https://docs.example.com/AGENTS.md")
