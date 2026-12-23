"""Integration tests for the knowledge router (Task 1.3 fills ``/knowledge/*``).

These exercise the real handlers wired to a :class:`KnowledgeService` backed by
in-memory SQLite (via dependency override), proving the route layer:

* indexes chunks through ``POST /knowledge/index``;
* runs the full hybrid pipeline through ``POST /knowledge/search`` and returns
  attributed, reranked :class:`RetrievedChunk` JSON;
* full-syncs a source from inline files and prunes vanished files through
  ``POST /knowledge/sync`` (Task 1.4).

Hermetic: in-memory SQLite (StaticPool so the app's worker thread shares the
connection), deterministic embedding, fixture reranker. No network.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.main import create_app
from scf_api.routers import knowledge as knowledge_router
from scf_api.routers.knowledge import (
    get_knowledge_service,
    get_knowledge_session_factory,
)
from scf_api.settings import get_settings
from scf_contracts import Chunk
from scf_contracts.enums import SyncMode
from scf_db.base import Base
from scf_db.models import (
    AuditLog,
    KnowledgeSource,
    KnowledgeSyncRun,
    RetrievalChunk,
    Workspace,
)
from scf_db.models.enums import RunStatus
from scf_db.models.world import WorldAllowance, WorldDocument
from scf_db.session import create_session_factory
from scf_knowledge import (
    DeterministicEmbeddingClient,
    FixtureRerankerClient,
    GracefulReranker,
    JinaRerankerClient,
    KnowledgeService,
    sync_source,
)
from scf_knowledge.sync import SYNC_BATCH_FILES, commit_limit
from scf_obs.metrics import RecordingMetrics, render_prometheus, reset_metrics, set_metrics

WORKSPACE_ID = "00000000-0000-0000-0000-0000000000a1"


@pytest.fixture
def session_factory() -> sessionmaker[Session]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return create_session_factory(engine)


@pytest.fixture
def source_id(session_factory: sessionmaker[Session]) -> uuid.UUID:
    with session_factory() as session:
        workspace = Workspace(id=uuid.UUID(WORKSPACE_ID), name="Acme", slug="acme")
        session.add(workspace)
        session.flush()
        source = KnowledgeSource(
            workspace_id=workspace.id, kind="repo", name="api", uri="github.com/org/api"
        )
        session.add(source)
        session.flush()
        src_id = source.id
        session.commit()
    return src_id


@pytest.fixture
def service(session_factory: sessionmaker[Session]) -> KnowledgeService:
    return KnowledgeService.from_session_factory(
        session_factory,
        DeterministicEmbeddingClient(dimension=256),
        FixtureRerankerClient(),
    )


@pytest.fixture
def client(
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    authenticate_app: Callable[..., FastAPI],
) -> Iterator[TestClient]:
    app = create_app()
    authenticate_app(app)  # principal authenticated in WORKSPACE_ID
    app.dependency_overrides[get_knowledge_service] = lambda: service
    app.dependency_overrides[get_knowledge_session_factory] = lambda: session_factory
    with TestClient(app) as c:
        yield c


@pytest.fixture
def sync_dir(client: TestClient, tmp_path: Path) -> Path:
    """The workspace's sync directory, under a configured SCF_KNOWLEDGE_SYNC_ROOT."""
    settings = get_settings().model_copy(update={"knowledge_sync_root": str(tmp_path / "sync")})
    client.app.dependency_overrides[get_settings] = lambda: settings
    workspace = tmp_path / "sync" / WORKSPACE_ID
    workspace.mkdir(parents=True)
    return workspace


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """The syncs ``POST /knowledge/sync`` hands the worker, recorded and never run."""
    jobs: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        knowledge_router, "enqueue_source_sync", lambda sid, **kw: jobs.append((sid, kw))
    )
    return jobs


def _run_job(
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: str,
    job: dict[str, Any],
    **kwargs: Any,
) -> Any:
    """Run an enqueued tree sync as the worker's ``sync_source_task`` does."""
    with session_factory() as session:
        source = session.get(KnowledgeSource, uuid.UUID(source_id))
        assert source is not None
        config = source.config
    return sync_source(
        service,
        source_id,
        job["root"],
        mode=SyncMode(job["mode"]),
        base_ref=job["base_ref"],
        head_ref=job["head_ref"],
        prune=job["prune"],
        max_commits=commit_limit(config),
        **kwargs,
    )


def _seed_other_workspace(
    session_factory: sessionmaker[Session],
) -> tuple[uuid.UUID, uuid.UUID]:
    """Create a second tenant (workspace + source) and return their ids."""
    other_ws = uuid.uuid4()
    with session_factory() as session:
        session.add(Workspace(id=other_ws, name="Other", slug=f"other-{other_ws.hex[:8]}"))
        session.flush()
        source = KnowledgeSource(
            workspace_id=other_ws, kind="repo", name="other", uri="github.com/other/secret"
        )
        session.add(source)
        session.flush()
        other_src_id = source.id
        session.commit()
    return other_ws, other_src_id


def _index_payload(source_id: uuid.UUID) -> dict[str, object]:
    return {
        "source_id": str(source_id),
        "chunks": [
            {"content": "def validate_jwt(token): verify oauth2 signature", "path": "auth.py"},
            {"content": "def connect_postgres(): pooled database connection", "path": "db.py"},
            {"content": "def compute_rrf_score(): reciprocal rank fusion", "path": "rank.py"},
        ],
    }


def test_index_then_search_returns_attributed_chunks(
    client: TestClient, source_id: uuid.UUID
) -> None:
    indexed = client.post("/knowledge/index", json=_index_payload(source_id))
    assert indexed.status_code == 200, indexed.text
    assert indexed.json()["indexed"] == 3

    resp = client.post(
        "/knowledge/search",
        json={
            "query": "validate an oauth jwt token",
            "scope": {"workspace_id": WORKSPACE_ID},
            "k": 3,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # ADR-0018 envelope: the injected deterministic embedder + fixture reranker
    # are *configured* legs, and the response says so.
    assert body["legs"] == ["bm25", "vector"]
    assert body["vector_leg"] == "configured"
    assert body["rerank"] == "fixture"
    results = body["results"]
    assert results
    assert results[0]["path"] == "auth.py"
    assert results[0]["source_id"] == str(source_id)
    assert results[0]["source_uri"] == "github.com/org/api"
    assert results[0]["rerank_score"] is not None


def test_each_search_is_recorded_with_its_stages(client: TestClient, source_id: uuid.UUID) -> None:
    metrics = RecordingMetrics()
    set_metrics(metrics)
    try:
        for index_first in (False, True):
            if index_first:
                client.post("/knowledge/index", json=_index_payload(source_id))
            resp = client.post("/knowledge/search", json={"query": "validate an oauth jwt token"})
            assert resp.status_code == 200, resp.text
            assert bool(resp.json()["results"]) is index_first
    finally:
        reset_metrics()
    assert metrics.counter_value("scf_retrieval_requests_total", hit="false") == 1
    assert metrics.counter_value("scf_retrieval_requests_total", hit="true") == 1
    for stage in ("keyword", "semantic", "fusion", "rerank", "total"):
        assert metrics.histogram_totals("scf_retrieval_latency_seconds", stage=stage)[0] == 2
    assert metrics.histogram_totals("scf_reranker_delta")[0] == 1  # nothing to rerank at first
    assert WORKSPACE_ID not in render_prometheus(metrics)


def test_search_recovers_exact_identifier(client: TestClient, source_id: uuid.UUID) -> None:
    client.post("/knowledge/index", json=_index_payload(source_id))
    resp = client.post(
        "/knowledge/search",
        json={"query": "compute_rrf_score", "scope": {"workspace_id": WORKSPACE_ID}, "k": 3},
    )
    assert resp.status_code == 200, resp.text
    assert any(c["path"] == "rank.py" for c in resp.json()["results"])


def test_search_empty_index_returns_empty_results(client: TestClient) -> None:
    resp = client.post(
        "/knowledge/search",
        json={"query": "anything", "scope": {"workspace_id": WORKSPACE_ID}, "k": 5},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["results"] == []
    assert resp.json()["legs"] == ["bm25", "vector"]


@pytest.mark.parametrize(("k", "status"), [(-1, 422), (0, 422), (1, 200), (50, 200), (51, 422)])
def test_search_k_is_bounded_like_the_mcp_tool(client: TestClient, k: int, status: int) -> None:
    """#672: ``k`` is 1..50, the bound the MCP ``knowledge_search`` tool already has."""
    resp = client.post("/knowledge/search", json={"query": "anything", "k": k})
    assert resp.status_code == status, resp.text


def test_sync_full_indexes_inline_files(client: TestClient, source_id: uuid.UUID) -> None:
    resp = client.post(
        "/knowledge/sync",
        json={
            "source_id": str(source_id),
            "mode": "full",
            "files": {
                "auth/jwt.py": "def validate_jwt(token):\n    return verify(token)\n",
                "db/pool.py": "def connect_postgres():\n    return pool()\n",
            },
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["indexed"] >= 2
    assert body["deleted"] == 0

    found = client.post(
        "/knowledge/search",
        json={"query": "validate_jwt", "scope": {"workspace_id": WORKSPACE_ID}, "k": 3},
    )
    assert any(c["path"] == "auth/jwt.py" for c in found.json()["results"])


def test_sync_full_prunes_vanished_files(client: TestClient, source_id: uuid.UUID) -> None:
    base = {
        "source_id": str(source_id),
        "mode": "full",
        "files": {
            "a.py": "def a():\n    return 1\n",
            "b.py": "def b():\n    return 2\n",
        },
    }
    assert client.post("/knowledge/sync", json=base).status_code == 200

    # Re-sync with b.py removed: it must be pruned, a.py left untouched (skipped).
    second = client.post(
        "/knowledge/sync",
        json={
            "source_id": str(source_id),
            "mode": "full",
            "files": {"a.py": "def a():\n    return 1\n"},
        },
    )
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["deleted"] >= 1
    assert body["indexed"] == 0  # a.py unchanged -> skipped, not re-indexed


def test_sync_incremental_requires_root_and_base_ref(
    client: TestClient, source_id: uuid.UUID
) -> None:
    resp = client.post(
        "/knowledge/sync",
        json={"source_id": str(source_id), "mode": "incremental"},
    )
    assert resp.status_code == 422


def test_sync_full_requires_files_or_root(client: TestClient, source_id: uuid.UUID) -> None:
    resp = client.post(
        "/knowledge/sync",
        json={"source_id": str(source_id), "mode": "full"},
    )
    assert resp.status_code == 422


def test_sync_of_a_server_path_is_refused_when_no_sync_directory_is_configured(
    client: TestClient, source_id: uuid.UUID, tmp_path: Path
) -> None:
    (tmp_path / "a.py").write_text("a = 1\n", encoding="utf-8")
    resp = client.post("/knowledge/sync", json={"source_id": str(source_id), "root": str(tmp_path)})
    assert resp.status_code == 403, resp.text


def _end_run(
    session_factory: sessionmaker[Session], run_id: str, status: RunStatus = RunStatus.SUCCEEDED
) -> None:
    with session_factory() as session:
        run = session.get(KnowledgeSyncRun, uuid.UUID(run_id))
        assert run is not None
        run.status = status
        session.commit()


def test_sync_enqueues_a_root_inside_the_workspace_sync_directory_resolved(
    client: TestClient,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    sync_dir: Path,
    enqueued: list[tuple[str, dict[str, Any]]],
) -> None:
    (sync_dir / "repo").mkdir()
    (sync_dir / "repo" / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    for root in ("repo", str(sync_dir / "repo")):
        resp = client.post("/knowledge/sync", json={"source_id": str(source_id), "root": root})
        assert resp.status_code == 202, resp.text
        _end_run(session_factory, resp.json()["sync_run_id"])
    # The worker is handed the root this request resolved, never the caller's.
    assert [job["root"] for _, job in enqueued] == [os.path.realpath(sync_dir / "repo")] * 2


def test_a_sync_of_a_source_with_an_open_run_is_refused_naming_that_run(
    client: TestClient,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    sync_dir: Path,
    enqueued: list[tuple[str, dict[str, Any]]],
) -> None:
    (sync_dir / "repo").mkdir()
    (sync_dir / "repo" / "a.py").write_text("a = 1\n", encoding="utf-8")
    tree = {"source_id": str(source_id), "root": "repo"}
    run_id = client.post("/knowledge/sync", json=tree).json()["sync_run_id"]

    for status in (RunStatus.PENDING, RunStatus.RUNNING):
        _end_run(session_factory, run_id, status)
        for body in (tree, {"source_id": str(source_id), "files": {"b.py": "b = 2\n"}}):
            resp = client.post("/knowledge/sync", json=body)
            assert resp.status_code == 409, resp.text
            assert resp.json()["detail"] == f"sync run {run_id} of this source is {status.value}"
    assert len(enqueued) == 1

    _end_run(session_factory, run_id, RunStatus.FAILED)
    assert client.post("/knowledge/sync", json=tree).status_code == 202


@pytest.mark.parametrize("mode", ["full", "incremental"])
def test_sync_refuses_a_root_outside_the_workspace_sync_directory(
    client: TestClient, source_id: uuid.UUID, sync_dir: Path, mode: str
) -> None:
    other = sync_dir.parent / "00000000-0000-0000-0000-0000000000b2"
    other.mkdir()
    sibling = sync_dir.parent / f"{sync_dir.name}0"  # shares the workspace dir's prefix
    sibling.mkdir()
    (sync_dir / "escape").symlink_to(other, target_is_directory=True)
    for root in ("/etc", "..", f"../{other.name}", str(other), "escape", str(sibling)):
        resp = client.post(
            "/knowledge/sync",
            json={"source_id": str(source_id), "mode": mode, "root": root, "base_ref": "HEAD"},
        )
        assert resp.status_code == 403, (root, resp.text)


@pytest.mark.parametrize("mode", ["full", "incremental"])
def test_sync_refuses_a_root_that_is_missing_or_not_a_directory(
    client: TestClient,
    source_id: uuid.UUID,
    sync_dir: Path,
    enqueued: list[tuple[str, dict[str, Any]]],
    mode: str,
) -> None:
    (sync_dir / "file.txt").write_text("not a directory\n", encoding="utf-8")
    for root in ("does-not-exist", "file.txt"):
        resp = client.post(
            "/knowledge/sync",
            json={"source_id": str(source_id), "mode": mode, "root": root, "base_ref": "HEAD"},
        )
        assert resp.status_code == 422, (root, resp.text)
        assert "not a directory" in resp.json()["detail"]
    assert enqueued == []  # nothing reaches the worker to prune the index


# --------------------------------------------------------------------------- #
# Per-workspace isolation (cross-tenant data access fix)                       #
# --------------------------------------------------------------------------- #


def test_index_rejects_source_in_another_workspace(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    # The caller (WORKSPACE_ID) must not be able to write into a source owned by
    # a different tenant, even knowing its id.
    _, other_src_id = _seed_other_workspace(session_factory)
    resp = client.post(
        "/knowledge/index",
        json={"source_id": str(other_src_id), "chunks": [{"content": "x", "path": "x.py"}]},
    )
    assert resp.status_code == 404


def test_sync_rejects_source_in_another_workspace(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _, other_src_id = _seed_other_workspace(session_factory)
    resp = client.post(
        "/knowledge/sync",
        json={"source_id": str(other_src_id), "mode": "full", "files": {"a.py": "def a(): ..."}},
    )
    assert resp.status_code == 404


def test_search_cannot_read_another_workspace(
    client: TestClient,
    source_id: uuid.UUID,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
) -> None:
    # Seed the caller's own workspace through the API.
    client.post("/knowledge/index", json=_index_payload(source_id))
    # Seed a SECOND tenant's source directly (bypassing the API's workspace gate)
    # with a chunk that would match the query.
    other_ws, other_src_id = _seed_other_workspace(session_factory)
    service.index(
        str(other_src_id),
        [Chunk(content="def validate_jwt(token): TENANT B SECRET", path="secret.py")],
    )

    # Spoof attempt: pass tenant B's workspace_id in the request scope.
    spoof = client.post(
        "/knowledge/search",
        json={
            "query": "validate an oauth jwt token",
            "scope": {"workspace_id": str(other_ws)},
            "k": 10,
        },
    )
    assert spoof.status_code == 200
    assert all(c["source_id"] != str(other_src_id) for c in spoof.json()["results"])

    # Default (empty) scope must also stay within the caller's workspace.
    default = client.post(
        "/knowledge/search",
        json={"query": "validate an oauth jwt token", "k": 10},
    )
    assert default.status_code == 200
    returned = default.json()["results"]
    assert returned  # caller's own workspace results are present
    assert all(c["source_id"] != str(other_src_id) for c in returned)


# --------------------------------------------------------------------------- #
# HARD-03: /knowledge/search survives a reranker outage (weighted-RRF)         #
# --------------------------------------------------------------------------- #


def _degraded_reranker() -> GracefulReranker:
    """A GracefulReranker over a Jina client whose upstream always 503s."""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "unavailable"})

    inner = JinaRerankerClient(
        "jina-reranker-v2",
        provider="jina",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return GracefulReranker(inner, timeout_ms=800)


def test_search_survives_reranker_outage_with_weighted_rrf(
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    authenticate_app: Callable[..., FastAPI],
) -> None:
    # AC3 (API): a live reranker that always fails must not fail the search — the
    # route returns 200 with weighted-RRF order and every chunk's rerank_score is
    # null (the operator-visible degradation signal for the "reranker unavailable"
    # badge in the web panel).
    service = KnowledgeService.from_session_factory(
        session_factory,
        DeterministicEmbeddingClient(dimension=256),
        _degraded_reranker(),
    )
    app = create_app()
    authenticate_app(app)
    app.dependency_overrides[get_knowledge_service] = lambda: service
    app.dependency_overrides[get_knowledge_session_factory] = lambda: session_factory

    with TestClient(app) as client:
        indexed = client.post("/knowledge/index", json=_index_payload(source_id))
        assert indexed.status_code == 200, indexed.text

        resp = client.post(
            "/knowledge/search",
            json={
                "query": "validate an oauth jwt token",
                "scope": {"workspace_id": WORKSPACE_ID},
                "k": 3,
            },
        )

    assert resp.status_code == 200, resp.text
    results = resp.json()["results"]
    assert results, "a degraded reranker must still return weighted-RRF results"
    assert all(c["rerank_score"] is None for c in results)
    # The envelope names what this call did: the configured provider's call
    # degraded to weighted-RRF, so it reports "fallback", not "jina". The
    # server-side fallback telemetry agrees.
    assert resp.json()["rerank"] == "fallback"
    assert service.last_rerank is not None
    assert service.last_rerank.fallback_used is True


# --------------------------------------------------------------------------- #
# J retrieval: honest BM25-only search + strict-vector 503 (ADR-0018)          #
# --------------------------------------------------------------------------- #


@pytest.fixture
def bm25_only_client(
    session_factory: sessionmaker[Session],
    authenticate_app: Callable[..., FastAPI],
) -> Iterator[TestClient]:
    # The production default shape: no embedder, no reranker configured.
    service = KnowledgeService.from_session_factory(session_factory, None, None)
    app = create_app()
    authenticate_app(app)
    app.dependency_overrides[get_knowledge_service] = lambda: service
    app.dependency_overrides[get_knowledge_session_factory] = lambda: session_factory
    with TestClient(app) as c:
        yield c


def test_bm25_only_search_reports_unconfigured_vector_leg(
    bm25_only_client: TestClient, source_id: uuid.UUID
) -> None:
    indexed = bm25_only_client.post("/knowledge/index", json=_index_payload(source_id))
    assert indexed.status_code == 200, indexed.text
    assert indexed.json()["indexed"] == 3

    resp = bm25_only_client.post(
        "/knowledge/search",
        json={
            "query": "validate an oauth jwt token",
            "scope": {"workspace_id": WORKSPACE_ID},
            "k": 3,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["legs"] == ["bm25"]
    assert body["vector_leg"] == "unconfigured"
    assert body["rerank"] == "off"
    assert body["results"], "BM25-only mode must still answer keyword queries"
    assert body["results"][0]["path"] == "auth.py"
    assert all(c["rerank_score"] is None for c in body["results"])


def test_require_vector_returns_503_when_unconfigured(
    bm25_only_client: TestClient, source_id: uuid.UUID
) -> None:
    bm25_only_client.post("/knowledge/index", json=_index_payload(source_id))
    resp = bm25_only_client.post(
        "/knowledge/search",
        json={
            "query": "validate an oauth jwt token",
            "scope": {"workspace_id": WORKSPACE_ID},
            "k": 3,
            "require_vector": True,
        },
    )
    assert resp.status_code == 503, resp.text
    assert "unconfigured" in resp.json()["detail"]


def test_require_vector_succeeds_when_configured(client: TestClient, source_id: uuid.UUID) -> None:
    client.post("/knowledge/index", json=_index_payload(source_id))
    resp = client.post(
        "/knowledge/search",
        json={
            "query": "validate an oauth jwt token",
            "scope": {"workspace_id": WORKSPACE_ID},
            "k": 3,
            "require_vector": True,
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["vector_leg"] == "configured"


# --------------------------------------------------------------------------- #
# Tracker sources and commit history (spec J §2.3)                             #
# --------------------------------------------------------------------------- #


def _add_source(
    session_factory: sessionmaker[Session], workspace_id: str, **columns: object
) -> uuid.UUID:
    with session_factory() as session:
        source = KnowledgeSource(workspace_id=uuid.UUID(workspace_id), name="s", **columns)
        session.add(source)
        session.commit()
        return source.id


def test_sync_of_a_tracker_source_enqueues_the_worker_sync(
    client: TestClient,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scf_api.routers import knowledge as knowledge_router

    enqueued: list[str] = []
    monkeypatch.setattr(
        knowledge_router, "enqueue_source_sync", lambda sid, sync_run_id: enqueued.append(sid)
    )
    tracker = _add_source(
        session_factory,
        WORKSPACE_ID,
        kind="url",
        uri="https://github.com/org/api",
        config={"tracker": "github"},
    )

    resp = client.post("/knowledge/sync", json={"source_id": str(tracker), "mode": "full"})

    assert resp.status_code == 202, resp.text
    run = client.get(f"/knowledge/sources/{tracker}/sync").json()
    assert (run["status"], run["mode"]) == ("pending", "full")
    assert resp.json() == {
        "status": "enqueued",
        "source_id": str(tracker),
        "sync_run_id": run["id"],
    }
    assert enqueued == [str(tracker)]
    assert knowledge_router.SYNC_SOURCE_TASK == "scf.knowledge.sync_source"

    # Another tenant's tracker is never enqueued.
    other_ws, _ = _seed_other_workspace(session_factory)
    foreign = _add_source(
        session_factory,
        str(other_ws),
        kind="url",
        uri="https://github.com/other/secret",
        config={"tracker": "github"},
    )
    assert client.post("/knowledge/sync", json={"source_id": str(foreign)}).status_code == 404
    assert enqueued == [str(tracker)]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def test_sync_of_a_repo_source_indexes_commits_only_when_its_config_enables_them(
    client: TestClient,
    session_factory: sessionmaker[Session],
    service: KnowledgeService,
    sync_dir: Path,
    enqueued: list[tuple[str, dict[str, Any]]],
) -> None:
    repo = sync_dir / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "scf@example.com")
    _git(repo, "config", "user.name", "SCF Test")
    _git(repo, "config", "commit.gpgsign", "false")
    for i in range(2):
        (repo / "a.py").write_text(f"a = {i}\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", f"Commit {i}")

    plain = _add_source(session_factory, WORKSPACE_ID, kind="repo", uri="github.com/org/plain")
    enabled = _add_source(
        session_factory,
        WORKSPACE_ID,
        kind="repo",
        uri="github.com/org/history",
        config={"commits": {"enabled": True, "max_count": 1}},
    )
    for source in (plain, enabled):
        resp = client.post("/knowledge/sync", json={"source_id": str(source), "root": str(repo)})
        assert resp.status_code == 202, resp.text
    for sid, job in enqueued:
        _run_job(service, session_factory, sid, job)

    def commit_paths(source: uuid.UUID) -> list[str]:
        with session_factory() as session:
            paths = session.scalars(
                select(RetrievalChunk.path).where(RetrievalChunk.knowledge_source_id == source)
            )
            return sorted(p for p in paths if p and p.startswith("commits/"))

    assert commit_paths(plain) == []
    assert len(commit_paths(enabled)) == 1


def _chunk_count(session_factory: sessionmaker[Session], source: uuid.UUID) -> int:
    with session_factory() as session:
        return len(
            session.scalars(
                select(RetrievalChunk.id).where(RetrievalChunk.knowledge_source_id == source)
            ).all()
        )


def test_a_large_tree_sync_returns_before_it_runs_then_writes_in_batches(
    client: TestClient,
    session_factory: sessionmaker[Session],
    service: KnowledgeService,
    source_id: uuid.UUID,
    sync_dir: Path,
    enqueued: list[tuple[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = 5 * SYNC_BATCH_FILES
    for i in range(files):
        module = sync_dir / "big" / f"pkg{i % 25}" / f"m{i}.py"
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text(f"def f{i}():\n    return {i}\n", encoding="utf-8")
    assert client.get(f"/knowledge/sources/{source_id}/sync").json() is None

    resp = client.post("/knowledge/sync", json={"source_id": str(source_id), "root": "big"})

    # The request returned before the sync ran: nothing is written and the run is pending.
    assert resp.status_code == 202, resp.text
    run_id = resp.json()["sync_run_id"]
    assert _chunk_count(session_factory, source_id) == 0
    pending = client.get(f"/knowledge/sources/{source_id}/sync").json()
    assert (pending["id"], pending["status"], pending["mode"]) == (run_id, "pending", "full")
    ((sid, job),) = enqueued
    assert job["sync_run_id"] == run_id

    # The worker's sync writes one batch at a time, each committed on its own.
    writes: list[set[str | None]] = []
    index = service.index

    def counting_index(src: str, chunks: list[Chunk], **kw: Any) -> Any:
        writes.append({c.path for c in chunks})
        return index(src, chunks, **kw)

    monkeypatch.setattr(service, "index", counting_index)
    progress: list[int] = []
    result = _run_job(
        service, session_factory, sid, job, progress=lambda done, _: progress.append(done)
    )

    assert result.errors == []
    assert len(writes) == 5 and all(len(paths) <= SYNC_BATCH_FILES for paths in writes)
    assert progress == [SYNC_BATCH_FILES * n for n in range(1, 6)]
    with session_factory() as session:
        paths = set(
            session.scalars(
                select(RetrievalChunk.path).where(RetrievalChunk.knowledge_source_id == source_id)
            )
        )
    assert len(paths) == files


def test_a_policy_linked_outside_the_root_fails_the_run_without_its_content(
    client: TestClient,
    service: KnowledgeService,
    source_id: uuid.UUID,
    sync_dir: Path,
    tmp_path: Path,
    enqueued: list[tuple[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scf_worker.syncer import sync_source_task

    planted = "planted-marker-c41d"
    outside = tmp_path / "outside.txt"
    outside.write_text(f"{planted}: 1\n", encoding="utf-8")
    repo = sync_dir / "repo"
    (repo / ".scf").mkdir(parents=True)
    (repo / ".scf" / "policy.yaml").symlink_to(outside)
    (repo / "app.py").write_text("app = 1\n", encoding="utf-8")

    resp = client.post("/knowledge/sync", json={"source_id": str(source_id), "root": "repo"})
    assert resp.status_code == 202, resp.text
    ((sid, job),) = enqueued
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    # The worker is configured with the api's sync root, as on a server.
    monkeypatch.setattr("scf_worker.syncer.knowledge_sync_root", lambda: str(sync_dir.parent))
    with pytest.raises(ValueError):
        sync_source_task(sid, **job)

    status = client.get(f"/knowledge/sources/{source_id}/sync")
    assert status.json()["status"] == "failed"
    assert status.json()["error"] == "policy file is not a regular file in the repository"
    assert planted not in status.text


def test_sync_status_names_why_files_were_left_out(
    client: TestClient,
    service: KnowledgeService,
    source_id: uuid.UUID,
    sync_dir: Path,
    enqueued: list[tuple[str, dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scf_worker.syncer import sync_source_task

    repo = sync_dir / "repo"
    (repo / "generated").mkdir(parents=True)
    (repo / "generated" / "a.ts").write_text("export const a = 1;\n", encoding="utf-8")
    (repo / "app.py").write_text("app = 1\n", encoding="utf-8")

    resp = client.post("/knowledge/sync", json={"source_id": str(source_id), "root": "repo"})
    assert resp.status_code == 202, resp.text
    pending = client.get(f"/knowledge/sources/{source_id}/sync").json()
    assert (pending["files_skipped"], pending["files_skipped_sample"]) == ({}, [])
    ((sid, job),) = enqueued
    monkeypatch.setattr("scf_worker.syncer.build_knowledge_service", lambda: service)
    # The worker is configured with the api's sync root, as on a server.
    monkeypatch.setattr("scf_worker.syncer.knowledge_sync_root", lambda: str(sync_dir.parent))
    sync_source_task(sid, **job)

    status = client.get(f"/knowledge/sources/{source_id}/sync").json()
    assert status["status"] == "succeeded" and status["resources_skipped"] == 1
    assert status["files_skipped"] == {"excluded_dir": 1}
    assert status["files_skipped_sample"] == ["generated/ (excluded_dir)"]


def test_sync_progress_is_workspace_scoped(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _, foreign = _seed_other_workspace(session_factory)
    assert client.get(f"/knowledge/sources/{foreign}/sync").status_code == 404
    assert client.get("/knowledge/sources/not-a-source/sync").status_code == 404


# --------------------------------------------------------------------------- #
# GET /knowledge/sources (the web knowledge page)                              #
# --------------------------------------------------------------------------- #


def test_sources_are_workspace_scoped_with_counts_and_embedding_coverage(
    client: TestClient,
    service: KnowledgeService,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
) -> None:
    assert client.post("/knowledge/index", json=_index_payload(source_id)).status_code == 200
    with session_factory() as session:
        first = session.scalars(
            select(RetrievalChunk).where(RetrievalChunk.path == "auth.py")
        ).one()
        first.embedding = None
        session.commit()
    service.refresh_counts(str(source_id))
    empty = _add_source(session_factory, WORKSPACE_ID, kind="document", uri="docs/handbook")
    _, foreign = _seed_other_workspace(session_factory)
    service.index(str(foreign), [Chunk(content="other tenant", path="x.md")])

    resp = client.get("/knowledge/sources")

    assert resp.status_code == 200, resp.text
    rows = resp.json()
    # Sorted by name ("api" < "s"); the other workspace's source never appears.
    assert [r["id"] for r in rows] == [str(source_id), str(empty)]
    api, docs = rows
    assert (api["chunk_count"], api["embedded_chunk_count"], api["file_count"]) == (3, 2, 3)
    assert api["newest_chunk_at"] is not None
    assert (api["kind"], api["uri"], api["sync_mode"]) == ("repo", "github.com/org/api", "full")
    assert (docs["chunk_count"], docs["embedded_chunk_count"]) == (0, 0)
    assert docs["newest_chunk_at"] is None


def test_the_list_reads_stored_counts_and_never_the_chunk_table(
    client: TestClient, session_factory: sessionmaker[Session], source_id: uuid.UUID
) -> None:
    """#675: a sync and an index request store the counts; the list only reads them."""

    def counts() -> tuple[int, int, int]:
        (row,) = client.get("/knowledge/sources").json()
        return row["chunk_count"], row["embedded_chunk_count"], row["file_count"]

    sync = {"source_id": str(source_id), "files": {"a.md": "# A\n\nalpha\n", "b.md": "# B\n"}}
    assert client.post("/knowledge/sync", json=sync).status_code == 200
    chunks, embedded, files = counts()
    assert chunks == embedded >= 2 and files == 2
    sync["files"] = {"b.md": "# B\n"}  # a.md vanished
    assert client.post("/knowledge/sync", json=sync).status_code == 200
    assert counts() == (1, 1, 1)
    assert client.post("/knowledge/index", json=_index_payload(source_id)).status_code == 200

    statements: list[str] = []
    engine = session_factory.kw["bind"]
    event.listen(
        engine, "before_cursor_execute", lambda _c, _cur, sql, *_: statements.append(sql.lower())
    )
    assert counts() == (4, 4, 4)
    assert any("knowledge_source" in sql for sql in statements)
    assert not [sql for sql in statements if "retrieval_chunk" in sql or "count(" in sql]


def test_sources_flag_a_sync_older_than_the_freshness_sla(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC).replace(tzinfo=None)  # the column is naive UTC
    ago = lambda minutes: now - timedelta(minutes=minutes)  # noqa: E731
    cases: dict[str, dict[str, object]] = {
        "a-late": {"freshness_sla_minutes": 60, "last_synced_at": ago(120)},
        "b-fresh": {"freshness_sla_minutes": 60, "last_synced_at": ago(5)},
        "c-never": {"freshness_sla_minutes": 60},
        "d-no-sla": {"last_synced_at": ago(30 * 24 * 60)},
        "e-no-sla-never": {},
        # MCP sources share the MCP index's rule: 30 minutes unless they set their own.
        "f-mcp-never": {"kind": "mcp"},
        "g-mcp-fresh": {"kind": "mcp", "last_synced_at": ago(10)},
        "h-mcp-late": {"kind": "mcp", "last_synced_at": ago(45)},
        "i-mcp-own-sla": {"kind": "mcp", "freshness_sla_minutes": 60, "last_synced_at": ago(45)},
    }
    for name, columns in cases.items():
        with session_factory() as session:
            session.add(
                KnowledgeSource(
                    workspace_id=uuid.UUID(WORKSPACE_ID),
                    name=name,
                    uri=f"github.com/org/{name}",
                    **{"kind": "repo", **columns},
                )
            )
            session.commit()

    rows = client.get("/knowledge/sources").json()

    assert {r["name"]: (r["stale"], r["freshness_sla_minutes"]) for r in rows} == {
        "a-late": (True, 60),
        "b-fresh": (False, 60),
        "c-never": (True, 60),
        "d-no-sla": (False, None),
        "e-no-sla-never": (False, None),
        "f-mcp-never": (True, 30),
        "g-mcp-fresh": (False, 30),
        "h-mcp-late": (True, 30),
        "i-mcp-own-sla": (False, 60),
    }
    late = next(r for r in rows if r["name"] == "a-late")
    assert late["last_synced_at"].endswith("Z")  # served as UTC


def test_the_mcp_index_status_and_the_sources_list_share_one_staleness_rule() -> None:
    from datetime import UTC, datetime, timedelta

    from scf_api.services import mcp_index_service
    from scf_knowledge import sync

    assert mcp_index_service.is_stale is sync.is_stale
    assert not hasattr(mcp_index_service, "_is_stale")
    now = datetime.now(UTC)
    mcp = KnowledgeSource(kind="mcp", last_synced_at=now - timedelta(minutes=31))
    assert sync.freshness_sla_minutes(mcp) == sync.DEFAULT_MCP_FRESHNESS_SLA_MINUTES == 30
    assert sync.is_stale(mcp, now)
    assert not sync.is_stale(KnowledgeSource(kind="repo"), now)  # no SLA: never stale


def test_sources_never_return_config_or_uri_credentials(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _add_source(
        session_factory,
        WORKSPACE_ID,
        kind="url",
        uri="https://x-access-token:ghp_uri_secret@github.test/org/api?token=q_secret",
        config={"tracker": "github", "token": "cfg_secret", "headers": {"Authorization": "b"}},
    )
    # Scheme-less git remotes carry the token before the host too.
    with session_factory() as session:
        for name, uri in (
            ("z-gitlab", "oauth2:glpat-secret@gitlab.test/o/r"),
            ("z-github", "x-access-token:ghp_secret@github.test/o/r"),
        ):
            session.add(
                KnowledgeSource(
                    workspace_id=uuid.UUID(WORKSPACE_ID), kind="repo", name=name, uri=uri
                )
            )
        session.commit()

    resp = client.get("/knowledge/sources")

    assert resp.status_code == 200, resp.text
    assert "secret" not in resp.text and "Authorization" not in resp.text
    assert "glpat" not in resp.text and "ghp_" not in resp.text
    row, github, gitlab = resp.json()  # by name: "s" < "z-github" < "z-gitlab"
    assert row["uri"] == "https://github.test/org/api"
    assert (gitlab["uri"], github["uri"]) == ("gitlab.test/o/r", "github.test/o/r")
    assert row["tracker"] == "github"
    assert set(row) == {
        "id",
        "name",
        "kind",
        "uri",
        "tracker",
        "syncable",
        "sync_error",
        "sync_mode",
        "sync_status",
        "web_format",
        "drive",
        "refresh_minutes",
        "next_refresh_at",
        "failures",
        "last_synced_at",
        "last_synced_commit",
        "freshness_sla_minutes",
        "stale",
        "chunk_count",
        "embedded_chunk_count",
        "file_count",
        "newest_chunk_at",
    }


def test_sources_need_only_read_and_refuse_the_unauthenticated(
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    authenticate_app: Callable[..., FastAPI],
) -> None:
    from scf_api.deps import Principal
    from scf_contracts import UserRole

    viewer_principal = Principal(
        user_id=uuid.uuid4(),
        workspace_id=uuid.UUID(WORKSPACE_ID),
        role=UserRole.VIEWER,
        auth_method="test",
        scopes=["read"],
    )
    app = create_app()
    app.dependency_overrides[get_knowledge_session_factory] = lambda: session_factory
    with TestClient(app) as anonymous:
        assert anonymous.get("/knowledge/sources").status_code == 401

    authenticate_app(app, viewer_principal)
    with TestClient(app) as viewer:
        resp = viewer.get("/knowledge/sources")
    assert resp.status_code == 200, resp.text
    assert [r["id"] for r in resp.json()] == [str(source_id)]


def test_only_trackers_scf_can_read_are_syncable(
    client: TestClient, session_factory: sessionmaker[Session], source_id: uuid.UUID
) -> None:
    for name, kind, config in (
        ("b-tracker", "url", {"tracker": "github"}),
        ("c-jira", "url", {"tracker": "jira"}),
        ("c-other", "url", {"tracker": "other"}),
        ("d-page", "url", {}),
        ("e-repo-claiming-tracker", "repo", {"tracker": "github"}),
    ):
        with session_factory() as session:
            session.add(
                KnowledgeSource(
                    workspace_id=uuid.UUID(WORKSPACE_ID),
                    kind=kind,
                    name=name,
                    uri=f"https://github.com/org/{name}",
                    config=config,
                )
            )
            session.commit()

    rows = client.get("/knowledge/sources").json()

    assert {r["name"]: r["syncable"] for r in rows} == {
        "api": False,
        "b-tracker": True,
        "c-jira": True,
        "c-other": False,
        "d-page": False,
        "e-repo-claiming-tracker": False,
    }


def _last_synced(session_factory: sessionmaker[Session], source: uuid.UUID) -> object:
    with session_factory() as session:
        found = session.get(KnowledgeSource, source)
        assert found is not None
        return found.last_synced_at


def test_a_successful_sync_records_freshness_and_a_failed_one_never_does(
    client: TestClient,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    sync_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scf_api.routers import knowledge as knowledge_router

    # Refused (422) and failed (a bad ref raises mid-sync) syncs leave it never-synced.
    assert client.post("/knowledge/sync", json={"source_id": str(source_id)}).status_code == 422
    bad_ref = client.post(
        "/knowledge/sync",
        json={
            "source_id": str(source_id),
            "mode": "incremental",
            "root": str(sync_dir),
            "base_ref": "--output=x",
        },
    )
    assert bad_ref.status_code == 422, bad_ref.text
    # A tracker sync is only enqueued here; the worker records it when it runs.
    monkeypatch.setattr(knowledge_router, "enqueue_source_sync", lambda _id, **_kw: None)
    tracker = _add_source(
        session_factory,
        WORKSPACE_ID,
        kind="url",
        uri="https://github.com/org/api",
        config={"tracker": "github"},
    )
    assert client.post("/knowledge/sync", json={"source_id": str(tracker)}).status_code == 202
    assert _last_synced(session_factory, source_id) is None
    assert _last_synced(session_factory, tracker) is None

    ok = client.post(
        "/knowledge/sync", json={"source_id": str(source_id), "files": {"a.md": "# A\n\nText."}}
    )

    assert ok.status_code == 200 and ok.json()["errors"] == [], ok.text
    assert _last_synced(session_factory, source_id) is not None
    (row,) = [r for r in client.get("/knowledge/sources").json() if r["id"] == str(source_id)]
    assert row["last_synced_at"] is not None


def test_a_sync_that_reports_errors_does_not_record_freshness(
    client: TestClient,
    session_factory: sessionmaker[Session],
    source_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scf_api.routers import knowledge as knowledge_router
    from scf_contracts import IndexResult

    monkeypatch.setattr(
        knowledge_router,
        "full_sync",
        lambda _svc, sid, _files, prune: IndexResult(source_id=sid, errors=["embedding: down"]),
    )

    resp = client.post("/knowledge/sync", json={"source_id": str(source_id), "files": {"a": "b"}})

    assert resp.status_code == 200, resp.text
    assert _last_synced(session_factory, source_id) is None


# --------------------------------------------------------------------------- #
# /knowledge/sources/{id}/reading: reading a source for facts (#760)           #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("role", ["viewer", "member", "admin"])
def test_every_source_starts_off_and_only_an_admin_switches_one_on(
    client: TestClient,
    source_id: uuid.UUID,
    authenticate_app: Callable[..., FastAPI],
    role: str,
) -> None:
    from scf_api.deps import Principal
    from scf_contracts import UserRole

    authenticate_app(
        client.app,
        Principal(
            user_id=uuid.uuid4(),
            workspace_id=uuid.UUID(WORKSPACE_ID),
            role=UserRole(role),
            auth_method="test",
            scopes=["*"],
        ),
    )
    url = f"/knowledge/sources/{source_id}/reading"
    off = client.get(url)
    assert off.status_code == 200, off.text
    assert (off.json()["pages_per_day"], off.json()["pages_today"]) == (0, 0)

    put = client.put(url, json={"pages_per_day": 25})

    allowed = role == "admin"
    assert put.status_code == (200 if allowed else 403), put.text
    assert client.get(url).json()["pages_per_day"] == (25 if allowed else 0)


def test_the_reading_is_audited_and_says_what_it_used_and_cost(
    client: TestClient, session_factory: sessionmaker[Session], source_id: uuid.UUID
) -> None:
    url = f"/knowledge/sources/{source_id}/reading"
    with session_factory() as session:
        source = session.get_one(KnowledgeSource, source_id)
        source.config = {"include_commits": True, "world": {"queued_sync": "then"}}
        for version, (status, text, cost) in enumerate(
            [
                ("done", "a", "0.5"),
                ("waiting", "a", "0"),
                ("failed", "a", "0.25"),
                ("failed", None, "0"),  # too long to read
                ("cancelled", "a", "0"),
            ]
        ):
            session.add(
                WorldDocument(
                    workspace_id=source.workspace_id,
                    knowledge_source_id=source_id,
                    source_ref="a",
                    path="a.md",
                    version=version,
                    content_hash="a",
                    text=text,
                    status=status,
                    attempts=4,
                    error="why",
                    cost_usd=Decimal(cost),
                )
            )
        session.add(
            WorldAllowance(
                workspace_id=source.workspace_id,
                bucket=f"source:{source_id}",
                day=datetime.now(UTC).date(),
                used=7,
            )
        )
        session.commit()

    seen = client.get(url).json()
    assert (seen["pages_today"], seen["cost_usd"]) == (7, 0.75)
    assert seen["documents"] == {"done": 1, "waiting": 1, "failed": 2, "cancelled": 1}

    # Off, then on: what waited or failed is tried again, unless it cannot be read at all.
    assert client.put(url, json={"pages_per_day": 0}).json()["documents"] == seen["documents"]
    saved = client.put(url, json={"pages_per_day": 25}).json()
    assert saved["documents"] == {"done": 1, "pending": 2, "failed": 1, "cancelled": 1}

    with session_factory() as session:
        assert session.get_one(KnowledgeSource, source_id).config == {
            "include_commits": True,
            "world": {"queued_sync": "then", "pages_per_day": 25},
        }
        entries = session.scalars(
            select(AuditLog).where(AuditLog.action == "knowledge_source.reading_changed")
        ).all()
        changes = [(e.before, e.after) for e in entries]
        off, on = (
            {
                "pages_per_day": pages,
                "versions_kept": 5,
                "read_scans": False,
                "read_recordings": False,
            }
            for pages in (0, 25)
        )
        assert (off, on) in changes


@pytest.mark.parametrize("pages", [-1, 10_001, "x", None])
def test_a_daily_limit_out_of_bounds_is_refused(
    client: TestClient, source_id: uuid.UUID, pages: object
) -> None:
    url = f"/knowledge/sources/{source_id}/reading"
    assert client.put(url, json={"pages_per_day": pages}).status_code == 422
    assert client.get(url).json()["pages_per_day"] == 0


def test_an_admin_says_how_many_versions_of_a_document_are_kept(
    client: TestClient, source_id: uuid.UUID, session_factory: sessionmaker[Session]
) -> None:
    url = f"/knowledge/sources/{source_id}/reading"
    with session_factory() as session:
        for version in (1, 2, 3):
            session.add(
                WorldDocument(
                    workspace_id=uuid.UUID(WORKSPACE_ID),
                    knowledge_source_id=source_id,
                    source_ref="a",
                    version=version,
                    content_hash="a",
                    text="words",
                    status="done",
                )
            )
        session.commit()
    assert client.get(url).json()["versions_kept"] == 5
    for bad in (0, 51):
        assert client.put(url, json={"pages_per_day": 0, "versions_kept": bad}).status_code == 422
    saved = client.put(url, json={"pages_per_day": 0, "versions_kept": 1})
    assert saved.json()["versions_kept"] == 1
    # A limit saved without it leaves it as it is.
    assert client.put(url, json={"pages_per_day": 3}).json()["versions_kept"] == 1
    with session_factory() as session:
        rows = session.scalars(select(WorldDocument).order_by(WorldDocument.version))
        assert [row.text for row in rows] == [None, None, "words"]


def test_switching_scans_on_has_the_next_push_look_at_them_all(
    client: TestClient, source_id: uuid.UUID, session_factory: sessionmaker[Session]
) -> None:
    kept = []
    for saved in ({"pages_per_day": 3}, {"pages_per_day": 3, "read_scans": True}):
        with session_factory() as session:
            session.get_one(KnowledgeSource, source_id).last_synced_commit = "a" * 40
            session.commit()
        client.put(f"/knowledge/sources/{source_id}/reading", json=saved)
        with session_factory() as session:
            kept.append(session.get_one(KnowledgeSource, source_id).last_synced_commit)
    assert kept == ["a" * 40, None]


def test_scans_are_read_only_when_an_admin_says_so_too(
    client: TestClient, source_id: uuid.UUID
) -> None:
    url = f"/knowledge/sources/{source_id}/reading"
    assert client.put(url, json={"pages_per_day": 3}).json()["read_scans"] is False
    # Only what is added by hand may be a recording (#785).
    sound = client.put(url, json={"pages_per_day": 3, "read_recordings": True})
    assert (sound.status_code, "Added by hand" in sound.text) == (422, True)
    saved = client.put(url, json={"pages_per_day": 3, "read_scans": True})
    assert saved.json()["read_scans"] is True
    assert client.put(url, json={"pages_per_day": 4}).json()["read_scans"] is True
    # Without a limit nothing is read, scans neither.
    assert client.put(url, json={"pages_per_day": 0}).json()["read_scans"] is False


def test_the_reading_of_another_workspaces_source_is_not_found(
    client: TestClient, session_factory: sessionmaker[Session], source_id: uuid.UUID
) -> None:
    _, foreign = _seed_other_workspace(session_factory)
    url = f"/knowledge/sources/{foreign}/reading"
    assert client.get(url).status_code == 404
    assert client.put(url, json={"pages_per_day": 5}).status_code == 404
