"""``GET /repositories/{id}/readiness`` answers with the gaps admission refuses on (#609)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers import repositories as module
from scf_contracts import UserRole
from scf_db.models import RepositoryConnection, Workspace

#: The workspace the ``agent_session`` fixture seeds (kept local, per repo convention).
TEST_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-000000000609")
GAP = {"code": "no_tests_command", "detail": "the policy declares no tests_command"}


class FakeCelery:
    def __init__(self) -> None:
        self.answer: Any = [GAP]
        self.sent: list[tuple[str, list[Any]]] = []
        self.forgotten = 0
        self.options: dict[str, Any] = {}

    def send_task(self, name: str, *, args: list[Any], **options: Any) -> FakeCelery:
        self.options = options
        self.sent.append((name, args))
        return self

    def get(self, timeout: float) -> Any:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def forget(self) -> None:
        self.forgotten += 1


@pytest.fixture
def celery(monkeypatch: pytest.MonkeyPatch) -> FakeCelery:
    fake = FakeCelery()
    monkeypatch.setattr(module, "celery_app", lambda: fake)
    return fake


@pytest.fixture
def client(agent_session: Session) -> Iterator[TestClient]:
    agent_session.add(Workspace(id=OTHER_WS, name="Other", slug="other-609"))
    agent_session.commit()
    app = create_app()
    app.dependency_overrides[get_db] = lambda: agent_session
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=uuid.uuid4(), workspace_id=TEST_WORKSPACE_ID, role=UserRole.VIEWER, scopes=["*"]
    )
    with TestClient(app) as tc:
        yield tc


def _connect(session: Session, workspace_id: uuid.UUID = TEST_WORKSPACE_ID, **kw: Any) -> uuid.UUID:
    row = RepositoryConnection(
        workspace_id=workspace_id,
        repo_id="42",
        name="acme/widgets-609",
        default_branch="develop",
        **kw,
    )
    session.add(row)
    session.commit()
    return row.id


def test_a_reader_sees_the_gaps_of_the_default_branch(
    client: TestClient, agent_session: Session, celery: FakeCelery
) -> None:
    resp = client.get(f"/repositories/{_connect(agent_session)}/readiness")

    assert resp.status_code == 200
    assert resp.json() == {"repository": "acme/widgets-609", "ready": False, "gaps": [GAP]}
    assert celery.sent == [
        (module.READINESS_TASK, [str(TEST_WORKSPACE_ID), "acme/widgets-609", "develop"])
    ]
    assert "queue" not in celery.options  # so it goes to the default queue, which workers read
    assert celery.forgotten == 1


def test_no_gap_is_ready(client: TestClient, agent_session: Session, celery: FakeCelery) -> None:
    celery.answer = []
    body = client.get(f"/repositories/{_connect(agent_session)}/readiness").json()
    assert (body["ready"], body["gaps"]) == (True, [])


def test_another_workspaces_or_an_inactive_repository_is_not_found_and_not_asked_about(
    client: TestClient, agent_session: Session, celery: FakeCelery
) -> None:
    foreign = _connect(agent_session, OTHER_WS)
    inactive = _connect(agent_session, is_active=False)
    for connection_id in (foreign, inactive, uuid.uuid4()):
        assert client.get(f"/repositories/{connection_id}/readiness").status_code == 404
    assert celery.sent == []


def test_a_worker_that_does_not_answer_is_not_reported_as_ready(
    client: TestClient, agent_session: Session, celery: FakeCelery
) -> None:
    celery.answer = TimeoutError()
    resp = client.get(f"/repositories/{_connect(agent_session)}/readiness")
    assert (resp.status_code, resp.json()["detail"]) == (503, "worker_unavailable")
    assert celery.forgotten == 1
