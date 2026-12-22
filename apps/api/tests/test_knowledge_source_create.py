"""A knowledge source made (#532, #592) and deleted (#673) over the API."""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Iterator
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
from scf_api.routers.knowledge import get_knowledge_service, get_knowledge_session_factory
from scf_api.settings import get_settings
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import (
    AuditLog,
    KnowledgeSource,
    KnowledgeSyncRun,
    RepositoryConnection,
    RetrievalChunk,
    Workspace,
)
from scf_db.models.enums import RunStatus
from scf_db.session import create_session_factory
from scf_knowledge import DeterministicEmbeddingClient, FixtureRerankerClient, KnowledgeService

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
        session.add(Workspace(id=WORKSPACE_ID, name="Mine", slug="mine"))
        session.add(Workspace(id=OTHER_ID, name="Other", slug="other"))
        session.commit()
    return sf


def _connection(
    factory: sessionmaker[Session],
    workspace_id: uuid.UUID,
    *,
    active: bool = True,
    host: str = "git.example.test",
    provider: str = "github",
) -> uuid.UUID:
    with factory() as session:
        row = RepositoryConnection(
            workspace_id=workspace_id,
            repo_id=str(uuid.uuid4()),
            name=f"example-org/repo-{uuid.uuid4().hex[:6]}",
            host=host,
            provider=provider,
            is_active=active,
        )
        session.add(row)
        session.commit()
        return row.id


def _client(
    factory: sessionmaker[Session],
    authenticate_app: Callable[..., FastAPI],
    principal: Principal | None = None,
    sync_root: Path | None = None,
) -> TestClient:
    app = authenticate_app(create_app(), principal)
    app.dependency_overrides[get_knowledge_session_factory] = lambda: factory
    service = KnowledgeService.from_session_factory(
        factory, DeterministicEmbeddingClient(dimension=256), FixtureRerankerClient()
    )
    app.dependency_overrides[get_knowledge_service] = lambda: service
    if sync_root is not None:
        settings = get_settings().model_copy(update={"knowledge_sync_root": str(sync_root)})
        app.dependency_overrides[get_settings] = lambda: settings
    return TestClient(app)


@pytest.fixture
def client(
    factory: sessionmaker[Session], authenticate_app: Callable[..., FastAPI]
) -> Iterator[TestClient]:
    with _client(factory, authenticate_app) as c:
        yield c


def test_creates_a_repo_source_bound_to_the_connection(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    connection = _connection(factory, WORKSPACE_ID)
    resp = client.post(
        "/knowledge/sources",
        json={"repository_connection_id": str(connection), "freshness_sla_minutes": 60},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    with factory() as session:
        row = session.get(KnowledgeSource, uuid.UUID(body["id"]))
        repo = session.get(RepositoryConnection, connection)
        assert row is not None and repo is not None
        assert row.workspace_id == WORKSPACE_ID
        assert row.repository_connection_id == connection
        assert row.kind.value == "repo"
        assert row.uri == f"git.example.test/{repo.name}"
        assert body["name"] == repo.name
    assert body["kind"] == "repo"
    assert body["freshness_sla_minutes"] == 60
    assert body["chunk_count"] == 0
    # Listed by GET /knowledge/sources, under the name knowledge_document takes.
    assert [s["id"] for s in client.get("/knowledge/sources").json()] == [body["id"]]


def test_a_repository_on_another_github_server_is_still_indexed(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    """Runs refuse it, but indexing its files reaches no GitHub server."""
    connection = _connection(factory, WORKSPACE_ID, host="git.example.test")
    made = client.post("/knowledge/sources", json={"repository_connection_id": str(connection)})
    files = {"a.py": "def a():\n    return 1\n"}

    synced = client.post("/knowledge/sync", json={"source_id": made.json()["id"], "files": files})

    assert synced.status_code == 200, synced.text
    [source] = client.get("/knowledge/sources").json()
    assert source["chunk_count"] > 0


def test_name_overrides_the_connection_name_and_a_second_source_conflicts(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    connection = str(_connection(factory, WORKSPACE_ID))
    made = client.post(
        "/knowledge/sources", json={"repository_connection_id": connection, "name": "backend"}
    )
    assert made.status_code == 201, made.text
    assert made.json()["name"] == "backend"
    again = client.post("/knowledge/sources", json={"repository_connection_id": connection})
    assert again.status_code == 409


@pytest.mark.parametrize("which", ["other workspace", "inactive", "missing"])
def test_a_foreign_inactive_or_missing_connection_is_not_found(
    client: TestClient, factory: sessionmaker[Session], which: str
) -> None:
    connection = {
        "other workspace": lambda: _connection(factory, OTHER_ID),
        "inactive": lambda: _connection(factory, WORKSPACE_ID, active=False),
        "missing": uuid.uuid4,
    }[which]()
    resp = client.post("/knowledge/sources", json={"repository_connection_id": str(connection)})
    assert resp.status_code == 404
    with factory() as session:
        assert session.scalars(select(KnowledgeSource)).all() == []


def test_issues_of_a_connected_github_repository_become_a_tracker_source(
    client: TestClient, factory: sessionmaker[Session], enqueued: list[tuple[str, dict[str, Any]]]
) -> None:
    connection = _connection(factory, WORKSPACE_ID, host="github.com")
    body = {"repository_connection_id": str(connection)}
    files = client.post("/knowledge/sources", json=body)
    assert files.status_code == 201, files.text

    made = client.post("/knowledge/sources", json={**body, "content": "issues"})

    assert made.status_code == 201, made.text
    source = made.json()
    with factory() as session:
        repo = session.get_one(RepositoryConnection, connection).name
        assert session.get_one(KnowledgeSource, uuid.UUID(source["id"])).workspace_id == (
            WORKSPACE_ID
        )
    assert (source["kind"], source["tracker"], source["syncable"]) == ("url", "github", True)
    assert (source["uri"], source["name"]) == (f"https://github.com/{repo}", f"{repo} issues")
    assert client.post("/knowledge/sources", json={**body, "content": "issues"}).status_code == 409

    # Its sync is a run, so the source shows how it ended: failed, and why.
    sync = client.post("/knowledge/sync", json={"source_id": source["id"]}).json()
    assert enqueued == [(source["id"], {"sync_run_id": sync["sync_run_id"]})]
    with factory() as session:
        run = session.get_one(KnowledgeSyncRun, uuid.UUID(sync["sync_run_id"]))
        assert run.status == RunStatus.PENDING
        run.status, run.error = RunStatus.FAILED, "tracker_not_connected: no connection"
        session.commit()
    listed = {s["id"]: s for s in client.get("/knowledge/sources").json()}
    assert listed[source["id"]]["sync_status"] == "failed"
    assert listed[source["id"]]["sync_error"] == "tracker_not_connected: no connection"
    assert listed[source["id"]]["last_synced_at"] is None
    assert listed[files.json()["id"]]["sync_status"] is None


@pytest.mark.parametrize(
    ("where", "status"),
    [
        ({"host": "git.example.test"}, 422),
        ({"host": "github.com", "provider": "gitlab"}, 422),
        ({"host": "github.com", "active": False}, 404),
        ({"host": "github.com", "workspace_id": OTHER_ID}, 404),
    ],
)
def test_issues_of_any_other_repository_are_refused(
    client: TestClient, factory: sessionmaker[Session], where: dict[str, Any], status: int
) -> None:
    connection = _connection(factory, **{"workspace_id": WORKSPACE_ID, **where})
    resp = client.post(
        "/knowledge/sources",
        json={"repository_connection_id": str(connection), "content": "issues"},
    )
    assert resp.status_code == status, resp.text
    local = client.post("/knowledge/sources", json={"root": "a", "content": "issues"})
    assert local.status_code == 422
    with factory() as session:
        assert session.scalars(select(KnowledgeSource)).all() == []


def test_a_viewer_cannot_create_a_source(
    factory: sessionmaker[Session], authenticate_app: Callable[..., FastAPI]
) -> None:
    viewer = Principal(
        user_id=uuid.uuid4(),
        workspace_id=WORKSPACE_ID,
        role=UserRole.VIEWER,
        auth_method="test",
        scopes=["read"],
    )
    connection = _connection(factory, WORKSPACE_ID)
    with _client(factory, authenticate_app, viewer) as c:
        resp = c.post("/knowledge/sources", json={"repository_connection_id": str(connection)})
    assert resp.status_code == 403


# --------------------------------------------------------------------------- #
# A local checkout source: a root in the workspace's sync directory (#592)     #
# --------------------------------------------------------------------------- #


@pytest.fixture
def sync_root(tmp_path: Path) -> Path:
    """SCF_KNOWLEDGE_SYNC_ROOT with both workspaces' directories and a checkout in mine."""
    for workspace in (WORKSPACE_ID, OTHER_ID):
        (tmp_path / "sync" / str(workspace)).mkdir(parents=True)
    checkout = tmp_path / "sync" / str(WORKSPACE_ID) / "example-app"
    checkout.mkdir()
    (checkout / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    return tmp_path / "sync"


@pytest.fixture
def local(
    factory: sessionmaker[Session], authenticate_app: Callable[..., FastAPI], sync_root: Path
) -> Iterator[TestClient]:
    with _client(factory, authenticate_app, sync_root=sync_root) as c:
        yield c


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    jobs: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        knowledge_router, "enqueue_source_sync", lambda sid, **kw: jobs.append((sid, kw))
    )
    return jobs


def _sources(factory: sessionmaker[Session]) -> list[KnowledgeSource]:
    with factory() as session:
        return list(session.scalars(select(KnowledgeSource)).all())


def test_a_root_makes_a_source_without_a_connection_that_syncs_by_id(
    local: TestClient,
    factory: sessionmaker[Session],
    sync_root: Path,
    enqueued: list[tuple[str, dict[str, Any]]],
) -> None:
    resp = local.post("/knowledge/sources", json={"root": "example-app"})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert (body["kind"], body["name"], body["uri"], body["syncable"]) == (
        "repo",
        "example-app",
        "example-app",
        True,
    )
    (row,) = _sources(factory)
    assert row.workspace_id == WORKSPACE_ID
    assert row.repository_connection_id is None
    assert row.config == {"root": "example-app"}
    assert [s["id"] for s in local.get("/knowledge/sources").json()] == [body["id"]]

    sync = local.post("/knowledge/sync", json={"source_id": body["id"]})
    assert sync.status_code == 202, sync.text
    # The worker gets the stored root as this request resolved it.
    checkout = sync_root / str(WORKSPACE_ID) / "example-app"
    assert [job["root"] for _, job in enqueued] == [os.path.realpath(checkout)]

    # The same checkout spelled another way is the same source.
    again = local.post("/knowledge/sources", json={"root": f"{checkout}/./", "name": "x"})
    assert again.status_code == 409, again.text


def test_a_root_outside_the_workspace_sync_directory_is_refused(
    local: TestClient, factory: sessionmaker[Session], sync_root: Path
) -> None:
    mine = sync_root / str(WORKSPACE_ID)
    other = sync_root / str(OTHER_ID)
    sibling = sync_root / f"{WORKSPACE_ID}0"  # shares my directory's prefix
    sibling.mkdir()
    (mine / "escape").symlink_to(other, target_is_directory=True)
    for root in ("/etc", "..", f"../{OTHER_ID}", str(other), "escape", str(sibling)):
        resp = local.post("/knowledge/sources", json={"root": root})
        assert resp.status_code == 403, (root, resp.text)
    (mine / "file.txt").write_text("not a directory\n", encoding="utf-8")
    for root in ("does-not-exist", "file.txt", "a\u0000b"):
        resp = local.post("/knowledge/sources", json={"root": root})
        assert resp.status_code == 422, (root, resp.text)
    assert _sources(factory) == []


def test_a_root_is_refused_when_no_sync_directory_is_configured(
    client: TestClient, factory: sessionmaker[Session]
) -> None:
    resp = client.post("/knowledge/sources", json={"root": "example-app"})
    assert resp.status_code == 403, resp.text
    assert _sources(factory) == []


@pytest.mark.parametrize(
    "body", [{}, {"repository_connection_id": str(uuid.uuid4()), "root": "example-app"}]
)
def test_a_source_names_exactly_one_of_a_connection_or_a_root(
    local: TestClient, body: dict[str, str]
) -> None:
    assert local.post("/knowledge/sources", json=body).status_code == 422


def test_a_stored_root_swapped_for_a_link_out_is_refused_at_sync(
    local: TestClient, sync_root: Path, enqueued: list[tuple[str, dict[str, Any]]]
) -> None:
    source_id = local.post("/knowledge/sources", json={"root": "example-app"}).json()["id"]
    checkout = sync_root / str(WORKSPACE_ID) / "example-app"
    checkout.rename(checkout.with_name("moved"))
    checkout.symlink_to(sync_root / str(OTHER_ID), target_is_directory=True)
    resp = local.post("/knowledge/sync", json={"source_id": source_id})
    assert resp.status_code == 403, resp.text
    assert enqueued == []


def test_another_workspace_cannot_create_read_or_sync_a_local_source(
    local: TestClient,
    factory: sessionmaker[Session],
    authenticate_app: Callable[..., FastAPI],
    sync_root: Path,
    enqueued: list[tuple[str, dict[str, Any]]],
) -> None:
    source_id = local.post("/knowledge/sources", json={"root": "example-app"}).json()["id"]
    outsider = Principal(
        user_id=uuid.uuid4(),
        workspace_id=OTHER_ID,
        role=UserRole.ADMIN,
        auth_method="test",
        scopes=["read", "write"],
    )
    with _client(factory, authenticate_app, outsider, sync_root) as other:
        assert other.get("/knowledge/sources").json() == []
        assert other.get(f"/knowledge/sources/{source_id}/sync").status_code == 404
        assert other.post("/knowledge/sync", json={"source_id": source_id}).status_code == 404
        # A root resolves in the outsider's own directory, so my checkout is out of reach.
        missing = other.post("/knowledge/sources", json={"root": "example-app"})
        assert missing.status_code == 422, missing.text
        escape = other.post("/knowledge/sources", json={"root": f"../{WORKSPACE_ID}/example-app"})
        assert escape.status_code == 403, escape.text
    assert enqueued == []
    assert len(_sources(factory)) == 1


# --------------------------------------------------------------------------- #
# Overlapping roots, and deleting a source (#673)                              #
# --------------------------------------------------------------------------- #


def test_a_root_covering_the_whole_workspace_directory_is_refused(
    local: TestClient, factory: sessionmaker[Session], sync_root: Path
) -> None:
    for root in (".", "example-app/..", str(sync_root / str(WORKSPACE_ID))):
        resp = local.post("/knowledge/sources", json={"root": root})
        assert resp.status_code == 409, (root, resp.text)
        assert "whole sync directory" in resp.json()["detail"]
    assert _sources(factory) == []


def test_a_root_that_overlaps_another_source_is_refused(
    local: TestClient, factory: sessionmaker[Session], sync_root: Path
) -> None:
    mine = sync_root / str(WORKSPACE_ID)
    (mine / "group" / "app" / "src").mkdir(parents=True)
    (mine / "group" / "app2").mkdir()
    (mine / "link").symlink_to(mine / "group", target_is_directory=True)
    made = local.post("/knowledge/sources", json={"root": "group/app"})
    assert made.status_code == 201, made.text
    for root in ("group", "group/app", "group/app/src", "link"):
        resp = local.post("/knowledge/sources", json={"root": root})
        assert resp.status_code == 409, (root, resp.text)
        assert made.json()["id"] in resp.json()["detail"]
    # A neighbour whose name shares a prefix does not overlap.
    for root in ("group/app2", "example-app"):
        resp = local.post("/knowledge/sources", json={"root": root})
        assert resp.status_code == 201, (root, resp.text)


def test_a_whole_directory_source_made_before_the_check_blocks_only_its_own_workspace(
    local: TestClient, factory: sessionmaker[Session]
) -> None:
    def whole(workspace_id: uuid.UUID) -> str:
        with factory() as session:
            row = KnowledgeSource(
                workspace_id=workspace_id,
                kind="repo",
                name=str(workspace_id),
                uri=".",
                config={"root": "."},
            )
            session.add(row)
            session.commit()
            return str(row.id)

    whole(OTHER_ID)
    made = local.post("/knowledge/sources", json={"root": "example-app"})
    assert made.status_code == 201, made.text
    assert local.delete(f"/knowledge/sources/{made.json()['id']}").status_code == 202

    with factory() as session:  # as the worker's deletion leaves it
        session.delete(session.get(KnowledgeSource, uuid.UUID(made.json()["id"])))
        session.commit()
    mine = whole(WORKSPACE_ID)
    refused = local.post("/knowledge/sources", json={"root": "example-app"})
    assert refused.status_code == 409 and mine in refused.json()["detail"]


@pytest.fixture(autouse=True)
def deletions(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The deletions handed to the worker, recorded and never run."""
    jobs: list[tuple[str, str]] = []
    monkeypatch.setattr(
        knowledge_router, "enqueue_source_delete", lambda sid, run_id: jobs.append((sid, run_id))
    )
    return jobs


def _run_deletion(
    factory: sessionmaker[Session], job: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """Run an enqueued deletion as the worker does."""
    from scf_worker.syncer import delete_source_task

    service = KnowledgeService.from_session_factory(factory, None, None)
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    source_id, run_id = job
    return delete_source_task(source_id, sync_run_id=run_id)


def _chunk_sources(factory: sessionmaker[Session]) -> list[str]:
    with factory() as session:
        return [str(sid) for sid in session.scalars(select(RetrievalChunk.knowledge_source_id))]


def _index(client: TestClient, source_id: str, *contents: str) -> None:
    chunks = [{"content": content, "path": f"{i}.md"} for i, content in enumerate(contents)]
    resp = client.post("/knowledge/index", json={"source_id": source_id, "chunks": chunks})
    assert resp.status_code == 200 and resp.json()["indexed"] == len(contents), resp.text


def test_deleting_a_source_removes_it_and_its_chunks_and_is_audited(
    local: TestClient,
    factory: sessionmaker[Session],
    sync_root: Path,
    deletions: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (sync_root / str(WORKSPACE_ID) / "kept").mkdir()
    gone = local.post("/knowledge/sources", json={"root": "example-app"}).json()["id"]
    kept = local.post("/knowledge/sources", json={"root": "kept"}).json()["id"]
    _index(local, gone, "the mistaken zeppelin notes", "more zeppelin notes")
    _index(local, kept, "the kept zeppelin notes")

    resp = local.delete(f"/knowledge/sources/{gone}")
    assert resp.status_code == 202, resp.text
    assert resp.json()["source_id"] == gone
    assert deletions == [(gone, resp.json()["sync_run_id"])]
    with factory() as session:
        (entry,) = session.scalars(select(AuditLog)).all()
        assert (entry.action, entry.workspace_id, str(entry.target_id)) == (
            "knowledge_source.delete_requested",
            WORKSPACE_ID,
            gone,
        )
        assert entry.actor_id is not None
        assert entry.before == {"name": "example-app", "kind": "repo", "uri": "example-app"}
    # Until the worker is done the source stays listed, and no sync or second delete starts.
    assert {s["id"] for s in local.get("/knowledge/sources").json()} == {gone, kept}
    assert local.delete(f"/knowledge/sources/{gone}").status_code == 409
    assert local.post("/knowledge/sync", json={"source_id": gone}).status_code == 409

    assert _run_deletion(factory, deletions[0], monkeypatch) == {
        "source_id": gone,
        "chunks_deleted": 2,
    }

    assert [s["id"] for s in local.get("/knowledge/sources").json()] == [kept]
    assert _chunk_sources(factory) == [kept]
    hits = local.post("/knowledge/search", json={"query": "zeppelin"}).json()["results"]
    assert [hit["source_id"] for hit in hits] == [kept]
    assert local.get(f"/knowledge/sources/{gone}/sync").status_code == 404
    assert local.delete(f"/knowledge/sources/{gone}").status_code == 404
    # Its root is free again.
    assert local.post("/knowledge/sources", json={"root": "example-app"}).status_code == 201


def test_another_workspace_cannot_delete_a_source(
    local: TestClient,
    factory: sessionmaker[Session],
    authenticate_app: Callable[..., FastAPI],
    sync_root: Path,
    deletions: list[tuple[str, str]],
) -> None:
    source_id = local.post("/knowledge/sources", json={"root": "example-app"}).json()["id"]
    _index(local, source_id, "mine")
    outsider = Principal(
        user_id=uuid.uuid4(),
        workspace_id=OTHER_ID,
        role=UserRole.ADMIN,
        auth_method="test",
        scopes=["read", "write"],
    )
    with _client(factory, authenticate_app, outsider, sync_root) as other:
        theirs = other.delete(f"/knowledge/sources/{source_id}")
        missing = other.delete(f"/knowledge/sources/{uuid.uuid4()}")
        # The answer does not say whether the id exists in another workspace.
        assert theirs.status_code == missing.status_code == 404
        assert theirs.json() == missing.json()
        assert other.delete("/knowledge/sources/not-a-source").status_code == 404
    assert deletions == []
    assert [str(s.id) for s in _sources(factory)] == _chunk_sources(factory) == [source_id]
    with factory() as session:
        assert session.scalars(select(AuditLog)).all() == []
        assert session.scalars(select(KnowledgeSyncRun)).all() == []


@pytest.mark.parametrize(
    ("role", "status"),
    [(UserRole.VIEWER, 403), (UserRole.AGENT_RUNNER, 403), (UserRole.MEMBER, 202)],
)
def test_deleting_a_source_takes_the_role_that_creates_one(
    local: TestClient,
    factory: sessionmaker[Session],
    authenticate_app: Callable[..., FastAPI],
    sync_root: Path,
    deletions: list[tuple[str, str]],
    role: UserRole,
    status: int,
) -> None:
    (sync_root / str(WORKSPACE_ID) / "second").mkdir()
    source_id = local.post("/knowledge/sources", json={"root": "example-app"}).json()["id"]
    caller = Principal(
        user_id=uuid.uuid4(), workspace_id=WORKSPACE_ID, role=role, auth_method="test", scopes=[]
    )
    with _client(factory, authenticate_app, caller, sync_root) as c:
        created = c.post("/knowledge/sources", json={"root": "second"}).status_code
        deleted = c.delete(f"/knowledge/sources/{source_id}").status_code
    assert deleted == status
    assert (created == 201) == (deleted == 202)
    assert len(deletions) == (status == 202)


def test_a_source_is_not_deleted_while_a_sync_of_it_is_open(
    local: TestClient,
    enqueued: list[tuple[str, dict[str, Any]]],
    deletions: list[tuple[str, str]],
) -> None:
    source_id = local.post("/knowledge/sources", json={"root": "example-app"}).json()["id"]
    sync = local.post("/knowledge/sync", json={"source_id": source_id})
    assert sync.status_code == 202 and len(enqueued) == 1
    resp = local.delete(f"/knowledge/sources/{source_id}")
    assert resp.status_code == 409 and sync.json()["sync_run_id"] in resp.json()["detail"]
    assert deletions == []


def test_a_deletion_that_cannot_be_enqueued_leaves_a_source_that_can_be_deleted(
    local: TestClient,
    factory: sessionmaker[Session],
    deletions: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_id = local.post("/knowledge/sources", json={"root": "example-app"}).json()["id"]

    def down(source_id: str, sync_run_id: str) -> None:
        raise ConnectionError("the broker is down")

    with monkeypatch.context() as broken:
        broken.setattr(knowledge_router, "enqueue_source_delete", down)
        with pytest.raises(ConnectionError):
            local.delete(f"/knowledge/sources/{source_id}")
    with factory() as session:
        (run,) = session.scalars(select(KnowledgeSyncRun)).all()
        assert run.status == RunStatus.FAILED
    assert local.delete(f"/knowledge/sources/{source_id}").status_code == 202
    assert [sid for sid, _ in deletions] == [source_id]
