"""``/failed-tasks``: an admin sees, retries and discards what failed for good (#950)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal
from scf_api.main import create_app
from scf_api.routers.failed_tasks import get_send_task
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import AuditLog, FailedTask, User, Workspace

pytestmark = pytest.mark.usefixtures("pg_engine")

ACK = {"acknowledge_repeat": True}


class Queue:
    """Stands in for the broker."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, list[Any], dict[str, Any], str]] = []
        self.down = False

    def __call__(self, name: str, args: list[Any], kwargs: dict[str, Any], task_id: str) -> None:
        if self.down:
            raise ConnectionError("no broker")
        self.sent.append((name, args, kwargs, task_id))


@pytest.fixture
def queue() -> Queue:
    return Queue()


@pytest.fixture
def factory(pg_engine) -> Iterator[sessionmaker[Session]]:
    Base.metadata.create_all(pg_engine)
    try:
        yield sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)
    finally:
        Base.metadata.drop_all(pg_engine)


@pytest.fixture
def client_for(
    factory: sessionmaker[Session], authenticate_app: Callable[..., FastAPI], queue: Queue
) -> Callable[..., TestClient]:
    def _make(workspace_id: uuid.UUID, role: UserRole = UserRole.ADMIN) -> TestClient:
        with factory() as session:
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
        app.dependency_overrides[get_send_task] = lambda: queue
        return TestClient(app)

    return _make


def _workspace(factory: sessionmaker[Session], slug: str) -> uuid.UUID:
    with factory() as session:
        row = Workspace(name=slug, slug=slug)
        session.add(row)
        session.commit()
        return row.id


@pytest.fixture
def workspace(factory: sessionmaker[Session]) -> uuid.UUID:
    return _workspace(factory, "a-950")


def _failed(
    factory: sessionmaker[Session], workspace_id: uuid.UUID | None, **over: Any
) -> uuid.UUID:
    now = datetime.now(UTC)
    values: dict[str, Any] = {
        "task_name": "scf.pm.resume_dispatch",
        "task_id": "t1",
        "fingerprint": uuid.uuid4().hex,
        "arguments": {"args": ["w"], "kwargs": {"n": 1}},
        "error": "ConnectionError: x",
        "first_failed_at": now,
        "last_failed_at": now,
    }
    with factory() as session:
        row = FailedTask(workspace_id=workspace_id, **(values | over))
        session.add(row)
        session.commit()
        return row.id


def _actions(factory: sessionmaker[Session]) -> list[str]:
    with factory() as session:
        rows = session.scalars(
            select(AuditLog).where(AuditLog.target_type == "failed_task").order_by(AuditLog.seq)
        )
        return [row.action for row in rows]


def test_an_admin_retries_a_task_once_and_it_is_audited(
    client_for: Any, workspace: uuid.UUID, factory: sessionmaker[Session], queue: Queue
) -> None:
    failed, admin = _failed(factory, workspace), client_for(workspace)
    [listed] = admin.get("/failed-tasks").json()
    assert (listed["id"], listed["retry_refused"]) == (str(failed), None)
    assert listed["arguments"] == {"args": ["w"], "kwargs": {"n": 1}}

    retried = admin.post(f"/failed-tasks/{failed}/retry", json=ACK)
    assert (retried.status_code, retried.json()["state"]) == (200, "retried")
    assert admin.post(f"/failed-tasks/{failed}/retry", json=ACK).status_code == 409
    assert admin.post(f"/failed-tasks/{failed}/discard").status_code == 409

    assert [sent[:3] for sent in queue.sent] == [("scf.pm.resume_dispatch", ["w"], {"n": 1})]
    assert _actions(factory) == ["failed_task.retried"]
    assert admin.get("/failed-tasks").json() == []
    assert len(admin.get("/failed-tasks?state=retried").json()) == 1


def test_two_retries_at_once_send_the_task_once(
    client_for: Any, workspace: uuid.UUID, factory: sessionmaker[Session], queue: Queue
) -> None:
    failed = _failed(factory, workspace)
    clients = [client_for(workspace) for _ in range(4)]
    with ThreadPoolExecutor(4) as pool:
        codes = pool.map(
            lambda c: c.post(f"/failed-tasks/{failed}/retry", json=ACK).status_code, clients
        )
    assert sorted(codes) == [200, 409, 409, 409]
    assert len(queue.sent) == 1


def test_a_retry_must_acknowledge_that_work_may_repeat(
    client_for: Any, workspace: uuid.UUID, factory: sessionmaker[Session], queue: Queue
) -> None:
    path, admin = f"/failed-tasks/{_failed(factory, workspace)}/retry", client_for(workspace)
    for body in ({}, {"acknowledge_repeat": False}):
        assert admin.post(path, json=body).status_code == 422
    assert queue.sent == [] and _actions(factory) == []


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"redacted": True}, "secret"),
        ({"arguments": None}, "too large"),
        ({"task_name": "scf.agent.run"}, "new run"),
        ({"task_name": "scf.knowledge.sync_source"}, "new sync"),
    ],
)
def test_a_task_that_would_not_run_as_it_was_is_not_retried(
    client_for: Any,
    workspace: uuid.UUID,
    factory: sessionmaker[Session],
    queue: Queue,
    over: dict[str, Any],
    why: str,
) -> None:
    failed, admin = _failed(factory, workspace, **over), client_for(workspace)
    assert why in admin.get("/failed-tasks").json()[0]["retry_refused"]
    refused = admin.post(f"/failed-tasks/{failed}/retry", json=ACK)
    assert refused.status_code == 409 and why in refused.json()["detail"]
    assert queue.sent == []

    assert admin.post(f"/failed-tasks/{failed}/discard").json()["state"] == "discarded"
    assert _actions(factory) == ["failed_task.discarded"]


def test_a_retry_the_queue_did_not_take_stays_open(
    client_for: Any, workspace: uuid.UUID, factory: sessionmaker[Session], queue: Queue
) -> None:
    failed, admin = _failed(factory, workspace), client_for(workspace)
    queue.down = True
    assert admin.post(f"/failed-tasks/{failed}/retry", json=ACK).status_code == 503
    queue.down = False
    assert admin.post(f"/failed-tasks/{failed}/retry", json=ACK).status_code == 200
    assert len(queue.sent) == 1
    assert _actions(factory) == [
        "failed_task.retried",
        "failed_task.retry_not_sent",
        "failed_task.retried",
    ]


def test_only_an_admin_of_the_workspace_sees_or_closes_it(
    client_for: Any, workspace: uuid.UUID, factory: sessionmaker[Session], queue: Queue
) -> None:
    unscoped = _failed(factory, None)
    failed = _failed(factory, workspace)
    # With one workspace, its admin also sees the deployment's own tasks.
    seen = {row["id"] for row in client_for(workspace).get("/failed-tasks").json()}
    assert seen == {str(unscoped), str(failed)}

    other = client_for(_workspace(factory, "b-950"))
    member = client_for(workspace, UserRole.MEMBER)
    assert other.get("/failed-tasks").json() == []
    assert member.get("/failed-tasks").status_code == 403
    for row in (failed, unscoped):
        for client, code in ((other, 404), (member, 403)):
            assert client.post(f"/failed-tasks/{row}/retry", json=ACK).status_code == code
            assert client.post(f"/failed-tasks/{row}/discard").status_code == code
    assert [r["id"] for r in client_for(workspace).get("/failed-tasks").json()] == [str(failed)]
    assert queue.sent == []
