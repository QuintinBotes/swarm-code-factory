"""A run's branch downloads as a git bundle, read like the run itself (#638)."""

from __future__ import annotations

import base64
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers import agent as agent_module
from scf_contracts import UserRole
from scf_db.models import AgentRun, Workspace
from scf_db.models.enums import RunStatus

#: The workspace the ``agent_session`` fixture seeds (kept local, per repo convention).
TEST_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-000000000638")
BUNDLE = b"# v2 git bundle\n"


class FakePending:
    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.forgotten = False

    def get(self, timeout: float) -> Any:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def forget(self) -> None:
        self.forgotten = True


class FakeCelery:
    def __init__(self, answer: Any) -> None:
        self.pending = FakePending(answer)
        self.sent: list[tuple[str, list[Any]]] = []

    def send_task(self, name: str, *, args: list[Any], **_: Any) -> FakePending:
        self.sent.append((name, args))
        return self.pending


@pytest.fixture
def celery(monkeypatch: pytest.MonkeyPatch) -> FakeCelery:
    fake = FakeCelery({"bundle": base64.b64encode(BUNDLE).decode()})
    monkeypatch.setattr(agent_module, "_celery_app", lambda: fake)
    return fake


@pytest.fixture
def client(agent_session: Session) -> Iterator[TestClient]:
    agent_session.add(Workspace(id=OTHER_WS, name="Other", slug="other-638"))
    agent_session.commit()
    app = create_app()
    app.dependency_overrides[get_db] = lambda: agent_session
    app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=uuid.uuid4(), workspace_id=TEST_WORKSPACE_ID, role=UserRole.VIEWER, scopes=["*"]
    )
    with TestClient(app) as tc:
        yield tc


def _run(
    session: Session, *, head: str = "b" * 40, workspace_id: uuid.UUID = TEST_WORKSPACE_ID
) -> uuid.UUID:
    run = AgentRun(
        workspace_id=workspace_id,
        status=RunStatus.ESCALATED,
        inputs={"context": {"repo_full_name": "acme/widgets"}},
        output={
            "artifacts": {"branch": "forge/run-1", "head_commit": head, "base_commit": "a" * 40}
        },
    )
    session.add(run)
    session.commit()
    return run.id


def _get(client: TestClient, run_id: uuid.UUID) -> Any:
    return client.get(f"/agent/runs/{run_id}/branch-bundle")


def test_a_reader_downloads_the_run_branch_named_in_the_headers(
    client: TestClient, agent_session: Session, celery: FakeCelery
) -> None:
    run_id = _run(agent_session)
    resp = _get(client, run_id)

    assert resp.status_code == 200
    assert resp.content == BUNDLE
    assert resp.headers["x-scf-branch"] == "forge/run-1"
    assert resp.headers["x-scf-commit"] == "b" * 40
    assert f"run-{run_id}.bundle" in resp.headers["content-disposition"]
    # The worker is asked for what the run recorded, and the backend copy is dropped.
    assert celery.sent == [
        (
            agent_module.EXPORT_BRANCH_TASK,
            [str(TEST_WORKSPACE_ID), "acme/widgets", "forge/run-1", "b" * 40, "a" * 40],
        )
    ]
    assert celery.pending.forgotten


def test_another_workspaces_run_is_not_found(
    client: TestClient, agent_session: Session, celery: FakeCelery
) -> None:
    assert _get(client, _run(agent_session, workspace_id=OTHER_WS)).status_code == 404
    assert celery.sent == []


def test_a_run_that_committed_nothing_has_no_bundle(
    client: TestClient, agent_session: Session, celery: FakeCelery
) -> None:
    assert _get(client, _run(agent_session, head="a" * 40)).status_code == 404
    assert celery.sent == []


def test_the_workers_reason_is_passed_on(
    client: TestClient, agent_session: Session, celery: FakeCelery
) -> None:
    celery.pending.answer = {"error": "forge/run-1 has moved on from the run's commit"}
    resp = _get(client, _run(agent_session))
    assert resp.status_code == 409
    assert "moved on" in resp.json()["detail"]


def test_no_worker_answer_is_503(
    client: TestClient, agent_session: Session, celery: FakeCelery
) -> None:
    celery.pending.answer = TimeoutError("no answer")
    resp = _get(client, _run(agent_session))
    assert resp.status_code == 503
    assert celery.pending.forgotten
