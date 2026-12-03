"""A review that requests changes sends its governed run back to work (#387 criterion 2)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.main import create_app
from scf_api.routers.integration import (
    get_feedback_session_factory,
    get_github_webhook_secret,
    get_review_client_factory,
    get_review_engine_factory,
)
from scf_api.services.change_outcomes import REVIEW_REVISION
from scf_db.base import Base
from scf_db.models import AgentRun, AuditLog, Project, RunStatus, Task, WorkflowRun, Workspace
from scf_integrations import sign_github_payload
from scf_integrations.errors import GitHubError
from scf_integrations.github import ReviewComment

WS = uuid.UUID("00000000-0000-0000-0000-0000000387a1")
SECRET = "whsec_review_revision_test"
REPO = "org/api"


class FakeGitHub:
    def __init__(self) -> None:
        self.permissions = {"writer": "write", "admin": "admin", "reader": "read"}
        self.error: GitHubError | None = None
        self.closed = 0

    def collaborator_permission(self, repo: str, user: str) -> str:
        assert repo == REPO
        if self.error:
            raise self.error
        return self.permissions.get(user, "none")

    def list_comments_for_review(self, repo: str, number: int, review_id: int) -> list[Any]:
        assert (repo, number) == (REPO, 7)
        return [ReviewComment(id=1, path="health.py", line=2, body="Return a dict." + "x" * 2000)]

    def close(self) -> None:
        self.closed += 1


class FakeEngine:
    def __init__(self) -> None:
        self.submitted: list[tuple[uuid.UUID, str, str, dict[str, Any]]] = []
        self.refuse = False

    async def atransition(
        self, run_id: uuid.UUID, event: str, *, actor: str = "system", **payload: Any
    ) -> str:
        if self.refuse:
            raise RuntimeError("no enabled transition from 'executing'")
        self.submitted.append((run_id, event, actor, payload))
        return "executing"


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with sf() as session:
        session.add(Workspace(id=WS, name="A", slug="a387"))
        session.commit()
    yield sf
    engine.dispose()


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def engine() -> FakeEngine:
    return FakeEngine()


@pytest.fixture
def client(
    factory: sessionmaker[Session], github: FakeGitHub, engine: FakeEngine
) -> Iterator[TestClient]:
    @contextmanager
    def engine_for(workspace_id: uuid.UUID) -> Iterator[FakeEngine]:
        assert workspace_id == WS
        yield engine

    app = create_app()
    app.dependency_overrides[get_github_webhook_secret] = lambda: SECRET
    app.dependency_overrides[get_feedback_session_factory] = lambda: factory
    app.dependency_overrides[get_review_client_factory] = lambda: (
        lambda _s, ws, repo: github if (ws, repo) == (WS, REPO) else None
    )
    app.dependency_overrides[get_review_engine_factory] = lambda: engine_for
    with TestClient(app) as tc:
        yield tc


def _run(factory: sessionmaker[Session], *, governed: bool = True) -> uuid.UUID | None:
    """An agent run whose pull request is #7; with its workflow run's id when governed."""
    with factory() as s:
        workflow_id = None
        if governed:
            project = Project(workspace_id=WS, name="Core", key="CORE")
            s.add(project)
            s.flush()
            task = Task(workspace_id=WS, project_id=project.id, key="CORE-1", title="T")
            s.add(task)
            s.flush()
            workflow = WorkflowRun(workspace_id=WS, task_id=task.id, context={})
            s.add(workflow)
            s.flush()
            workflow_id = workflow.id
        s.add(
            AgentRun(
                workspace_id=WS,
                workflow_run_id=workflow_id,
                status=RunStatus.SUCCEEDED,
                inputs={"context": {"repo_full_name": REPO}},
                output={"artifacts": {"pull_request": {"number": 7}}},
            )
        )
        s.commit()
        return workflow_id


def _review(
    client: TestClient,
    *,
    review_id: int = 900,
    login: str = "writer",
    state: str = "changes_requested",
    number: int = 7,
) -> None:
    payload = {
        "action": "submitted",
        "repository": {"full_name": REPO},
        "pull_request": {"number": number, "head": {"ref": "scf/feature"}},
        "review": {
            "id": review_id,
            "state": state,
            "body": "Please return a dict.",
            "user": {"login": login},
            "submitted_at": "2026-12-01T10:00:00Z",
        },
    }
    body = json.dumps(payload).encode()
    resp = client.post(
        "/integration/github/webhooks",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "pull_request_review",
            "X-Hub-Signature-256": sign_github_payload(SECRET, body),
        },
    )
    assert resp.status_code == 200, resp.text


def _audits(factory: sessionmaker[Session]) -> list[tuple[str | None, dict[str, Any]]]:
    with factory() as s:
        rows = s.scalars(select(AuditLog).where(AuditLog.action == REVIEW_REVISION)).all()
        return [(row.reason, row.details) for row in rows]


def test_a_writers_requested_changes_go_to_the_run_once_per_review(
    client: TestClient, factory: sessionmaker[Session], engine: FakeEngine, github: FakeGitHub
) -> None:
    workflow_id = _run(factory)
    _review(client)
    _review(client)  # GitHub redelivers it

    [(run_id, event, actor, payload)] = engine.submitted
    assert (run_id, event, actor) == (workflow_id, "changes_requested", "github:writer")
    assert payload["review_id"] == 900 and payload["pr_number"] == 7
    assert payload["body"] == "Please return a dict."
    [comment] = payload["comments"]
    assert (comment["path"], comment["line"]) == ("health.py", 2)
    assert len(comment["body"]) == 1_000  # bounded before it reaches the run
    assert _audits(factory) == [(None, {"review_id": 900, "submitted": True})]
    assert github.closed == 1

    _review(client, review_id=901, login="admin")  # a later review is its own request
    assert [p["review_id"] for *_, p in engine.submitted] == [900, 901]


@pytest.mark.parametrize(
    ("login", "reason"),
    [("reader", "no_write_access"), ("stranger", "no_write_access"), ("a/../b", "no_reviewer")],
)
def test_a_review_from_an_account_without_write_access_submits_nothing(
    client: TestClient,
    factory: sessionmaker[Session],
    engine: FakeEngine,
    login: str,
    reason: str,
) -> None:
    _run(factory)
    _review(client, login=login)
    assert engine.submitted == []
    assert _audits(factory) == [(reason, {"review_id": 900, "submitted": False})]


def test_a_pull_request_that_maps_to_no_run_submits_nothing(
    client: TestClient, factory: sessionmaker[Session], engine: FakeEngine
) -> None:
    _run(factory)
    _review(client, number=8)
    assert engine.submitted == []
    assert _audits(factory) == []


def test_an_ungoverned_run_is_not_sent_back(
    client: TestClient, factory: sessionmaker[Session], engine: FakeEngine
) -> None:
    _run(factory, governed=False)
    _review(client)
    assert engine.submitted == []
    assert _audits(factory) == [("not_governed", {"review_id": 900, "submitted": False})]


def test_when_github_cannot_say_or_the_run_is_busy_the_review_is_ignored_with_why(
    client: TestClient, factory: sessionmaker[Session], engine: FakeEngine, github: FakeGitHub
) -> None:
    _run(factory)
    github.error = GitHubError("boom", status_code=502)
    _review(client)
    github.error = None
    engine.refuse = True
    _review(client, review_id=901)
    assert engine.submitted == []
    assert [reason for reason, _ in _audits(factory)] == [
        "github_unavailable",
        "not_awaiting_review",
    ]


def test_an_approving_review_submits_nothing(
    client: TestClient, factory: sessionmaker[Session], engine: FakeEngine
) -> None:
    _run(factory)
    _review(client, state="approved")
    assert engine.submitted == []
    assert _audits(factory) == []
