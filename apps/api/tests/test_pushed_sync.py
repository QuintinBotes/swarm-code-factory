"""A push to a connected repository's default branch re-indexes its source (#948)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
import test_review_changes_requested as _base
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services import pushed_sync
from scf_api.services.pushed_sync import sync_pushed_sources
from scf_db.base import Base
from scf_db.models import KnowledgeSource, KnowledgeSyncRun, RepositoryConnection, Workspace
from scf_db.models.enums import RepoProvider, RunStatus
from scf_integrations import sign_github_payload

globals().update({name: getattr(_base, name) for name in ("factory", "github", "engine", "client")})

SHA = "a" * 40
URL = "https://github.com/Org/API"


@pytest.fixture(autouse=True)
def queued(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(pushed_sync, "enqueue_pushed_sync", lambda *ids: sent.append(ids))
    return sent


def _source(
    factory: sessionmaker[Session], workspace_id: uuid.UUID = _base.WS, **connection: Any
) -> uuid.UUID:
    with factory() as s:
        row = RepositoryConnection(
            workspace_id=workspace_id, repo_id="1", **{"name": _base.REPO, **connection}
        )
        s.add(row)
        s.flush()
        source = KnowledgeSource(
            workspace_id=workspace_id,
            kind="repo",
            name=row.name,
            uri=f"github.com/{row.name}",
            repository_connection_id=row.id,
        )
        s.add(source)
        s.commit()
        return source.id


def _runs(factory: sessionmaker[Session]) -> list[KnowledgeSyncRun]:
    with factory() as s:
        return list(s.scalars(select(KnowledgeSyncRun)))


def _push(client: TestClient, secret: str = _base.SECRET, **changes: Any) -> int:
    body = json.dumps(
        {"ref": "refs/heads/main", "after": SHA, "repository": {"html_url": URL}} | changes
    ).encode()
    headers = {"X-Hub-Signature-256": sign_github_payload(secret, body), "X-GitHub-Event": "push"}
    return client.post("/integration/github/webhooks", content=body, headers=headers).status_code


def test_pushes_to_the_default_branch_queue_one_run_until_it_starts(
    client: TestClient, factory: sessionmaker[Session], queued: list[tuple[str, str]]
) -> None:
    source_id = _source(factory)

    assert [_push(client), _push(client), _push(client, after="b" * 40)] == [200] * 3

    [run] = _runs(factory)
    assert (run.status, run.mode.value) == (RunStatus.PENDING, "incremental")
    assert queued == [(str(source_id), str(run.id))]

    # The run has read the branch: what is pushed now needs one after it.
    with factory() as s:
        s.get_one(KnowledgeSyncRun, run.id).status = RunStatus.RUNNING
        s.commit()
    _push(client, after="c" * 40)
    assert len(queued) == 2


def test_a_repeated_delivery_of_an_indexed_commit_starts_nothing(
    client: TestClient, factory: sessionmaker[Session], queued: list[tuple[str, str]]
) -> None:
    source_id = _source(factory)
    with factory() as s:
        s.get_one(KnowledgeSource, source_id).last_synced_commit = SHA
        s.commit()

    assert _push(client) == 200
    assert queued == []


@pytest.mark.parametrize(
    "changes",
    [
        {"ref": "refs/heads/feature"},
        {"ref": "refs/tags/main"},
        {"after": "0" * 40},
        {"repository": {"html_url": "https://ghe.example.com/org/api"}},
        {"repository": {"html_url": "https://github.com/org/other"}},
        {"repository": None},
        {"ref": 7},
    ],
)
def test_other_pushes_start_nothing(
    client: TestClient,
    factory: sessionmaker[Session],
    queued: list[tuple[str, str]],
    changes: dict[str, Any],
) -> None:
    _source(factory)
    assert _push(client, **changes) == 200
    assert queued == []


def test_an_unsigned_push_or_an_inactive_connection_starts_nothing(
    client: TestClient, factory: sessionmaker[Session], queued: list[tuple[str, str]]
) -> None:
    _source(factory, is_active=False)
    assert _push(client) == 200
    _source(factory, name="org/two")
    two = {"html_url": "https://github.com/org/two"}
    assert _push(client, secret="wrong", repository=two) == 401
    assert queued == []


def test_a_broker_that_is_down_fails_the_run_not_the_delivery(
    client: TestClient, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(*_ids: str) -> None:
        raise ConnectionError("no broker")

    _source(factory)
    monkeypatch.setattr(pushed_sync, "enqueue_pushed_sync", down)
    assert _push(client) == 200
    [run] = _runs(factory)
    assert (run.status, run.error) == (RunStatus.FAILED, "could not enqueue the run")


@pytest.fixture
def pg_factory(pg_engine: Engine) -> Iterator[sessionmaker[Session]]:
    Base.metadata.create_all(pg_engine)
    yield sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)
    Base.metadata.drop_all(pg_engine)


def test_concurrent_deliveries_queue_one_run_on_postgres(
    pg_factory: sessionmaker[Session], queued: list[tuple[str, str]]
) -> None:
    with pg_factory() as s:
        s.add(Workspace(id=_base.WS, name="A", slug="a948"))
        s.commit()
    _source(pg_factory)

    def push(n: int) -> None:
        sync_pushed_sources(
            pg_factory,
            RepoProvider.GITHUB,
            repository_url=URL,
            ref="refs/heads/main",
            after=f"{n + 1:040x}",
        )

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(push, range(8)))

    assert len(_runs(pg_factory)) == len(queued) == 1
