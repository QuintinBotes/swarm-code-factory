"""Reading sources again when they are due (#778)."""

from __future__ import annotations

import socket
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.security.ssrf import SsrfPinnedTransport
from scf_api.services.source_sync import RefreshJob, refresh_job
from scf_contracts import KnowledgeScope
from scf_db.models import KnowledgeSource, KnowledgeSyncRun, Workspace
from scf_db.models.enums import RunStatus
from scf_knowledge import DeterministicEmbeddingClient, FixtureRerankerClient, KnowledgeService
from scf_knowledge.fetch import Robots, WebClient
from scf_worker.tasks import knowledge_mcp, knowledge_refresh
from scf_worker.tasks.knowledge_refresh import refresh_sources, sync_connector_task

WS = uuid.UUID("00000000-0000-0000-0000-000000007781")
NOW = datetime(2026, 12, 20, 9, tzinfo=UTC)
#: An address that is public; nothing is ever sent there.
PUBLIC = "93.184.215.14"


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    sf = sessionmaker(bind=db_engine, expire_on_commit=False, class_=Session)
    with sf() as s:
        s.add(Workspace(id=WS, name="WS", slug="ws"))
        s.commit()
    return sf


@pytest.fixture
def service(factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> KnowledgeService:
    service = KnowledgeService.from_session_factory(
        factory, DeterministicEmbeddingClient(), FixtureRerankerClient()
    )
    monkeypatch.setattr(knowledge_refresh, "build_knowledge_service", lambda: service)
    return service


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> dict[str, httpx.Response]:
    """What each address answers, behind the guard the worker really uses."""
    Robots._kept.clear()
    answers: dict[str, httpx.Response] = {}

    def answer(request: httpx.Request) -> httpx.Response:
        # The guard put the checked address in the url, so the name is only in the header.
        assert request.url.host == PUBLIC
        url = f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode()}"
        found = answers.get(url, httpx.Response(404))
        body = httpx.ByteStream(found.content)
        return httpx.Response(found.status_code, headers=found.headers, stream=body)

    def client() -> WebClient:
        return WebClient(lambda _: SsrfPinnedTransport(inner=httpx.MockTransport(answer)))

    monkeypatch.setattr(knowledge_mcp, "_web_client", client)
    _names(monkeypatch, {"example.com": PUBLIC})
    return answers


def _names(monkeypatch: pytest.MonkeyPatch, hosts: dict[str, str]) -> None:
    def resolve(host: str, *_args: Any, **_kwargs: Any) -> list[Any]:
        if host not in hosts:
            raise OSError("no such name")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (hosts[host], 0))]

    monkeypatch.setattr("scf_api.security.ssrf.socket.getaddrinfo", resolve)


def _source(factory: sessionmaker[Session], **fields: Any) -> uuid.UUID:
    row = {
        "kind": "url",
        "uri": "https://example.com/a",
        "config": {"format": "page"},
        "refresh_minutes": 60,
        "next_refresh_at": NOW,
        **fields,
    }
    with factory() as s:
        source = KnowledgeSource(workspace_id=WS, name="Page", **row)
        s.add(source)
        s.commit()
        return source.id


def _get(factory: sessionmaker[Session], source_id: uuid.UUID) -> KnowledgeSource:
    with factory() as s:
        return s.get_one(KnowledgeSource, source_id)


def _runs(factory: sessionmaker[Session]) -> list[KnowledgeSyncRun]:
    with factory() as s:
        return list(s.scalars(select(KnowledgeSyncRun).order_by(KnowledgeSyncRun.created_at)))


def _utc(moment: datetime | None) -> datetime | None:
    return moment if moment is None or moment.tzinfo else moment.replace(tzinfo=UTC)


class Sent(list[tuple[RefreshJob, str]]):
    def __call__(self, job: RefreshJob, run_id: str) -> None:
        self.append((job, run_id))


def _sweep_and_sync(factory: sessionmaker[Session], at: datetime) -> None:
    sent = Sent()
    refresh_sources(factory, send=sent, now=at)
    for job, run_id in sent:
        sync_connector_task.run(**job.kwargs, sync_run_id=run_id)


# --- which sources ------------------------------------------------------------------ #


def test_only_sources_whose_time_has_come_are_read(factory) -> None:
    due = _source(factory)
    _source(factory, next_refresh_at=NOW + timedelta(minutes=1))
    _source(factory, refresh_minutes=None, next_refresh_at=None)
    sent = Sent()
    assert refresh_sources(factory, send=sent, now=NOW) == [str(due)]
    [(job, run_id)] = sent
    assert job.kwargs == {"source_id": str(due)}
    assert [str(run.id) for run in _runs(factory)] == [run_id]
    # Its next time is set at once: a sync that never reports back is not asked for again soon.
    assert _utc(_get(factory, due).next_refresh_at) == NOW + timedelta(hours=1)
    assert refresh_sources(factory, send=sent, now=NOW) == []


def test_every_kind_of_source_is_read_by_its_own_task(factory, monkeypatch, tmp_path: Path) -> None:
    (tmp_path / str(WS) / "app").mkdir(parents=True)
    monkeypatch.setattr(knowledge_refresh, "knowledge_sync_root", lambda: str(tmp_path))
    last = {"last_sync": {"root": "app", "prune": False}}
    of = {
        "repo": _source(factory, kind="repo", uri="github.com/o/r", config=last),
        "local": _source(factory, kind="repo", uri="app", config={"root": "app"}),
        "tracker": _source(factory, uri="https://github.com/o/r", config={"tracker": "github"}),
        "mcp": _source(factory, kind="mcp", uri="mcp://x", config={"index_status": "ready"}),
        "feed": _source(factory, uri="https://example.com/f", config={"format": "feed"}),
    }
    _source(factory, kind="repo", uri="never/synced", config={})
    sent = Sent()
    assert set(refresh_sources(factory, send=sent, now=NOW)) == {str(i) for i in of.values()}
    tasks = {job.kwargs["source_id"]: job for job, _ in sent}
    sync, connector = "scf.knowledge.sync_source", "scf.knowledge.sync_connector"
    assert {name: tasks[str(i)].task for name, i in of.items()} == {
        "repo": sync,
        "local": sync,
        "tracker": sync,
        "mcp": connector,
        "feed": connector,
    }
    root = str((tmp_path / str(WS) / "app").resolve())
    assert tasks[str(of["repo"])].kwargs["root"] == root
    assert (tasks[str(of["repo"])].kwargs["prune"], tasks[str(of["local"])].kwargs["prune"]) == (
        False,
        True,
    )


def test_a_checkout_that_is_gone_is_not_read_as_empty(factory, tmp_path: Path) -> None:
    source = _get(factory, _source(factory, kind="repo", uri="app", config={"root": "app"}))
    with pytest.raises(ValueError, match="missing"):
        refresh_job(source, str(tmp_path))
    with pytest.raises(ValueError, match="SCF_KNOWLEDGE_SYNC_ROOT"):
        refresh_job(source, None)


def test_a_source_that_is_being_read_is_left_alone(factory) -> None:
    source_id = _source(factory)
    with factory() as s:
        s.add(KnowledgeSyncRun(workspace_id=WS, knowledge_source_id=source_id, status="running"))
        s.commit()
    sent = Sent()
    assert (refresh_sources(factory, send=sent, now=NOW), sent) == ([], [])


def test_one_that_cannot_be_started_stops_no_other(factory) -> None:
    ids = {str(_source(factory)), str(_source(factory, uri="https://example.com/b"))}
    failed: list[str] = []

    def send(job: RefreshJob, run_id: str) -> None:
        if not failed:
            failed.append(job.kwargs["source_id"])
            raise RuntimeError("broker down")

    started = refresh_sources(factory, send=send, now=NOW)
    assert {*started, *failed} == ids
    assert sorted(run.status.value for run in _runs(factory)) == ["failed", "pending"]


def test_two_sweeps_at_once_open_one_run(pg_database: Engine) -> None:
    factory = sessionmaker(bind=pg_database, expire_on_commit=False, class_=Session)
    with factory() as s:
        s.add(Workspace(id=WS, name="WS", slug="ws"))
        s.commit()
    ids = [_source(factory, uri=f"https://example.com/{n}") for n in range(5)]
    barrier, sent = threading.Barrier(4), Sent()

    def sweep(_: int) -> list[str]:
        barrier.wait(timeout=60)
        return refresh_sources(factory, send=sent, now=NOW)

    with ThreadPoolExecutor(4) as pool:
        started = [one for some in pool.map(sweep, range(4)) for one in some]
    assert sorted(started) == sorted(map(str, ids))
    assert len(_runs(factory)) == len(sent) == 5


# --- reading, and failing ------------------------------------------------------------- #


def test_a_page_is_read_when_due_and_search_finds_it(factory, service, web) -> None:
    web["https://example.com/a"] = httpx.Response(200, html="<h1>Ports</h1><p>Use port 80.</p>")
    source_id = _source(factory)
    _sweep_and_sync(factory, NOW)
    [run] = _runs(factory)
    assert (run.status, run.error, run.resources_indexed) == (RunStatus.SUCCEEDED, None, 1)
    [hit] = service.search("port", KnowledgeScope(workspace_id=str(WS)))
    assert (hit.path, hit.metadata["url"]) == ("https://example.com/a", "https://example.com/a")
    source = _get(factory, source_id)
    assert (source.failures, source.chunk_count, source.last_synced_at is not None) == (0, 1, True)


def test_failing_doubles_the_wait_keeps_the_text_and_success_clears_it(
    factory, service, web
) -> None:
    web["https://example.com/a"] = httpx.Response(200, html="<p>Kept.</p>")
    source_id = _source(factory)
    _sweep_and_sync(factory, NOW)
    synced = _get(factory, source_id).last_synced_at
    web["https://example.com/a"] = httpx.Response(503)
    waits = []
    for _ in range(9):
        with factory() as s:
            s.get_one(KnowledgeSource, source_id).next_refresh_at = NOW
            s.commit()
        before = datetime.now(UTC)
        _sweep_and_sync(factory, NOW)
        after = _utc(_get(factory, source_id).next_refresh_at)
        assert after is not None
        waits.append(round((after - before) / timedelta(hours=1)))
    assert waits == [2, 4, 8, 16, 32, 64, 128, 168, 168]  # a week at most
    source = _get(factory, source_id)
    assert (source.failures, source.chunk_count, source.last_synced_at) == (9, 1, synced)
    assert _runs(factory)[-1].error == "The server said 503"

    web["https://example.com/a"] = httpx.Response(200, html="<p>Back.</p>")
    with factory() as s:
        s.get_one(KnowledgeSource, source_id).next_refresh_at = NOW
        s.commit()
    _sweep_and_sync(factory, NOW)
    assert _get(factory, source_id).failures == 0
    assert "Back." in service.search("back", KnowledgeScope(workspace_id=str(WS)))[0].content


def test_a_private_address_is_never_reached_also_after_a_redirect_or_a_second_lookup(
    factory, service, web, monkeypatch
) -> None:
    source_id = _source(factory)

    def error() -> str | None:
        with factory() as s:
            s.get_one(KnowledgeSource, source_id).next_refresh_at = NOW
            s.commit()
        _sweep_and_sync(factory, NOW)
        return _runs(factory)[-1].error

    for target in ("http://10.0.0.1/", "http://localhost/", "http://169.254.169.254/latest"):
        _names(monkeypatch, {"example.com": PUBLIC, "localhost": "127.0.0.1"})
        web["https://example.com/a"] = httpx.Response(302, headers={"location": target})
        assert "is not a public web address" in (error() or "")

    # The name answers with a private address from its second lookup on: every request asks
    # again and connects to what it checked.
    web["https://example.com/a"] = httpx.Response(200, html="<p>Secret.</p>")
    looked_up: list[str] = []

    def rebinding(host: str, *_args: Any, **_kwargs: Any) -> list[Any]:
        looked_up.append(host)
        address = PUBLIC if len(looked_up) == 1 else "10.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]

    Robots._kept.clear()
    monkeypatch.setattr("scf_api.security.ssrf.socket.getaddrinfo", rebinding)
    assert error() == "example.com is not a public web address"
    assert _get(factory, source_id).chunk_count == 0


def test_a_feeds_entry_is_kept_when_the_feed_drops_it(factory, service, web) -> None:
    def feed(*numbers: int) -> httpx.Response:
        items = [{"id": str(n), "title": f"Entry {n}", "text": f"Story {n}."} for n in numbers]
        return httpx.Response(200, json={"items": items})

    web["https://example.com/f"] = feed(1, 2)
    source_id = _source(factory, uri="https://example.com/f", config={"format": "json_feed"})
    _sweep_and_sync(factory, NOW)
    web["https://example.com/f"] = feed(2, 3)
    with factory() as s:
        s.get_one(KnowledgeSource, source_id).next_refresh_at = NOW
        s.commit()
    _sweep_and_sync(factory, NOW)
    hits = service.search("story", KnowledgeScope(workspace_id=str(WS)))
    assert {hit.path for hit in hits} == {"1", "2", "3"}
