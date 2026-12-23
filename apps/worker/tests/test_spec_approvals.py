"""An open pull request is told once of each change to a fact behind its spec (#775)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

import scf_worker.spec_approvals as spec_approvals
from scf_api.services.spec_facts import SpecApproval
from scf_api.services.world_service import make_world_service
from scf_contracts.run_context import PULL_REQUEST_KEY, PULL_REQUESTS_KEY
from scf_db.models import (
    Project,
    RunStatus,
    SpecVersion,
    Task,
    User,
    WorkflowRun,
    Workspace,
    WorldDecisionDue,
)
from scf_worker.spec_approvals import follow_spec_approvals, tell_pull_requests
from scf_world import SourceKind, StatementInput

WS = uuid.UUID(int=0x775)
SPEC = uuid.UUID(int=0x7750)


class Host:
    """The code host: it keeps the comments, and can be down."""

    def __init__(self) -> None:
        self.comments: list[tuple[str, int, str]] = []
        self.tries = 0
        self.down = False

    def __call__(self, *_: Any, **__: Any) -> Host:
        return self

    def token(self, _repo: str, permissions: dict[str, str]) -> str:
        assert permissions == {"pull_requests": "write"}
        return "t"

    def comment_pr(self, repo: str, number: int, body: str, *, token: str) -> None:
        self.tries += 1
        if self.down:
            raise RuntimeError("the host does not answer")
        self.comments.append((repo, number, body))


@pytest.fixture
def factory(db_engine: Engine) -> Iterator[sessionmaker[Session]]:
    made = sessionmaker(bind=db_engine, expire_on_commit=False, class_=Session)
    with made() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.flush()
        project = Project(workspace_id=WS, name="Core", key="CORE")
        s.add(project)
        s.add(User(id=uuid.UUID(int=1), workspace_id=WS, email="a@acme.test"))
        s.add(
            SpecVersion(
                workspace_id=WS,
                spec_id=SPEC,
                version_number=1,
                spec_key="SPEC-1",
                name="Search",
                status="draft",
                manifest_yaml="",
                spec_md="Search in Atlas",
                manifest={"id": "SPEC-1"},
            )
        )
        s.commit()
    yield made


def _run(factory: sessionmaker[Session], context: dict[str, Any], status: RunStatus) -> uuid.UUID:
    with factory() as s:
        project = s.query(Project).one()
        task = Task(
            workspace_id=WS,
            project_id=project.id,
            key=uuid.uuid4().hex[:8],
            title="Search",
            spec_id=SPEC,
            repo_targets=[{"repo": "acme/api", "base_branch": "main"}],
        )
        s.add(task)
        s.flush()
        run = WorkflowRun(
            workspace_id=WS,
            task_id=task.id,
            engine_backend="temporal",
            status=status,
            context=context,
        )
        s.add(run)
        s.commit()
        return run.id


def _say(factory: sessionmaker[Session], value: str, old: uuid.UUID | None = None) -> uuid.UUID:
    said = StatementInput(phrase="runs on", subject_name="Atlas", value=value)
    with factory() as s:
        world = make_world_service(s)
        if old is None:
            made = world.assert_input(WS, said, source_kind=SourceKind.PERSON, actor="u1")
        else:
            made = world.supersede(WS, old, said, source_kind=SourceKind.PERSON, actor="u1")
        s.commit()
        return made.fact.id


def _approve(factory: sessionmaker[Session]) -> None:
    with factory() as s, SpecApproval(s, WS) as approval:
        approval.begin(SPEC, actor=str(uuid.UUID(int=1)))
        approval.approved = True


def test_an_open_pull_request_is_told_once_of_each_change(factory: sessionmaker[Session]) -> None:
    fact = _say(factory, "Postgres 16")
    _approve(factory)
    _run(factory, {PULL_REQUEST_KEY: {"number": 7}}, RunStatus.RUNNING)
    _run(factory, {}, RunStatus.RUNNING)  # no pull request yet: its text will say it
    _run(factory, {PULL_REQUEST_KEY: {"number": 8}}, RunStatus.SUCCEEDED)
    host = Host()
    assert tell_pull_requests(factory, host_for=host) == 0

    fact = _say(factory, "Postgres 17", fact)
    assert [tell_pull_requests(factory, host_for=host) for _ in range(3)] == [1, 0, 0]
    [(repo, number, body)] = host.comments
    assert (repo, number) == ("acme/api", 7)
    assert "A fact behind this change's spec changed" in body
    assert "/specs/SPEC-1" in body and "Postgres" not in body

    _say(factory, "Postgres 18", fact)
    assert [tell_pull_requests(factory, host_for=host) for _ in range(2)] == [1, 0]


def test_a_group_without_the_primary_repository_is_told_in_its_first_pull_request(
    factory: sessionmaker[Session],
) -> None:
    fact = _say(factory, "Postgres 16")
    _approve(factory)
    group = [{"repository": "acme/web", "number": 3}, {"repository": "acme/docs", "number": 4}]
    _run(factory, {PULL_REQUESTS_KEY: group}, RunStatus.RUNNING)
    _say(factory, "Postgres 17", fact)
    host = Host()
    assert [tell_pull_requests(factory, host_for=host) for _ in range(2)] == [1, 0]
    assert [comment[:2] for comment in host.comments] == [("acme/web", 3)]


def test_a_host_that_is_down_is_tried_again_but_not_for_ever(
    factory: sessionmaker[Session],
) -> None:
    fact = _say(factory, "Postgres 16")
    _approve(factory)
    _run(factory, {PULL_REQUEST_KEY: {"number": 7}}, RunStatus.RUNNING)
    fact = _say(factory, "Postgres 17", fact)
    host = Host()
    host.down = True
    for _ in range(2):
        assert tell_pull_requests(factory, host_for=host) == 0
    host.down = False
    assert tell_pull_requests(factory, host_for=host) == 1

    _say(factory, "Postgres 18", fact)
    host.down, host.tries = True, 0
    for _ in range(8):
        tell_pull_requests(factory, host_for=host)
    assert host.tries == 5


def test_the_sweep_records_what_is_due_and_goes_on_past_trouble(
    factory: sessionmaker[Session], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _say(factory, "Postgres 16")
    with monkeypatch.context() as patched:
        patched.setattr(
            "scf_world.WorldModelService.record_decision",
            lambda *_, **__: (_ for _ in ()).throw(RuntimeError("down")),
        )
        _approve(factory)
    told: list[object] = []
    monkeypatch.setattr(spec_approvals, "tell_pull_requests", told.append)

    now = datetime.now(UTC) + timedelta(minutes=2)
    with monkeypatch.context() as patched:
        patched.setattr(
            spec_approvals, "settle", lambda *_, **__: (_ for _ in ()).throw(OSError("no disk"))
        )
        follow_spec_approvals(factory, tmp_path, now=now)
    assert len(told) == 1
    with factory() as s:
        assert s.query(WorldDecisionDue).count() == 1
    follow_spec_approvals(factory, tmp_path, now=now)
    with factory() as s:
        assert s.query(WorldDecisionDue).count() == 0
