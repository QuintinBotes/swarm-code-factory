"""SCF's own integration queue (#195): one entry per branch at a time, in order.

Hermetic: in-memory SQLite and a fake repository host that keeps a target branch
head and pull requests; no network.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts import RiskClass, RiskEvaluation, RiskRule, RiskRules
from scf_db.base import Base
from scf_db.models import AuditLog, IntegrationQueueEntry, Project, Task, WorkflowRun, Workspace
from scf_db.risk_repository import RiskRepository
from scf_integrations.errors import GitHubRefusedError
from scf_worker.tasks.integration_queue import (
    QueuedChange,
    ScfIntegrationQueue,
    Step,
    process_queue_step,
)
from scf_workflow.temporal.payloads import ChangeIntegrated

WS = uuid.UUID("00000000-0000-0000-0000-000000000196")
REPO = "acme/app"
AUTHORISATION = uuid.uuid4()
RULES = RiskRules(
    enforcement="enforcing",
    default=RiskClass.LOW,
    derive=[RiskRule(paths=["infra/**"], risk_class=RiskClass.HIGH)],
)
GREEN = [{"name": "ci", "status": "completed", "conclusion": "success"}]
PENDING = [{"name": "ci", "status": "in_progress"}]
FAILED = [{"name": "ci", "status": "completed", "conclusion": "failure"}]


class FakeHost:
    """A repository whose ``main`` moves as pull requests are integrated."""

    def __init__(self) -> None:
        self.main = "m0"
        self.prs: dict[int, dict[str, Any]] = {}
        self.checks: dict[str, list[dict[str, Any]]] = {}
        self.conflicts: set[int] = set()
        self.merges: list[tuple[int, str]] = []
        self.checked: list[str] = []
        self.permissions: list[dict[str, str]] = []

    def open(self, number: int, files: list[str] | None = None) -> str:
        head = f"{number}-on-{self.main}"
        self.prs[number] = {
            "state": "open",
            "merged": False,
            "head": {"sha": head},
            "base_head": self.main,
            "files": files or ["app/widget.py"],
        }
        return head

    def __call__(self, workspace_id: uuid.UUID, repo: str, permissions: dict[str, str]) -> Any:
        self.permissions.append(permissions)
        return self

    def get_pull_request(self, repo: str, number: int) -> dict[str, Any]:
        return self.prs[number]

    def behind_by(self, repo: str, base: str, head: str) -> int:
        [pr] = [p for p in self.prs.values() if p["head"]["sha"] == head]
        return 0 if pr["base_head"] == self.main else 1

    def update_pr_branch(self, repo: str, number: int, *, expected_head: str) -> None:
        if number in self.conflicts:
            raise GitHubRefusedError("merge conflict", status_code=422)
        pr = self.prs[number]
        assert pr["head"]["sha"] == expected_head
        pr["head"]["sha"], pr["base_head"] = f"{number}-on-{self.main}", self.main

    def check_runs_for_ref(self, repo: str, ref: str) -> list[dict[str, Any]]:
        self.checked.append(ref)
        return self.checks.get(ref, GREEN)

    def list_pr_files(self, repo: str, number: int) -> list[dict[str, Any]]:
        return [{"filename": f, "additions": 1, "deletions": 0} for f in self.prs[number]["files"]]

    def merge_pr(self, repo: str, number: int, *, method: str, expected_head: str) -> str:
        pr = self.prs[number]
        if pr["head"]["sha"] != expected_head:
            raise GitHubRefusedError("Head branch was modified", status_code=409)
        self.merges.append((number, expected_head))
        self.main = f"merge-{number}"
        pr.update(state="closed", merged=True, merge_commit_sha=self.main)
        return self.main

    def close(self) -> None:
        pass


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    with session_factory() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.commit()
    yield session_factory
    engine.dispose()


@pytest.fixture
def host() -> FakeHost:
    return FakeHost()


def _enqueue(factory: sessionmaker[Session], number: int, head: str, kicks: list[Any]) -> None:
    with factory() as s:
        classification = RiskRepository(s).record_classification(
            WS,
            RiskEvaluation(derived_class=RiskClass.LOW, final_class=RiskClass.LOW),
            commit_sha=head,
            signals={},
            enforcement_mode="enforcing",
        )
        s.commit()
    queue = ScfIntegrationQueue(factory, kick=lambda *a, **k: kicks.append(a))
    commit = queue.enqueue(
        QueuedChange(
            workspace_id=WS,
            repository=REPO,
            target_branch="main",
            pr_number=number,
            head_sha=head,
            method="squash",
            risk_class="low",
            classification_id=classification.id,
            authorisation_id=AUTHORISATION,
            workflow_run_id=None,
        )
    )
    assert commit is None  # it waits in the queue


def _step(factory: sessionmaker[Session], host: FakeHost) -> Step:
    return process_queue_step(
        factory, WS, REPO, "main", host=host, rules=lambda ws, repo, branch: RULES
    )


def _drain(factory: sessionmaker[Session], host: FakeHost, limit: int = 20) -> None:
    for _ in range(limit):
        if _step(factory, host) == "idle":
            return
    raise AssertionError("the queue never drained")


def _entries(factory: sessionmaker[Session]) -> dict[int, IntegrationQueueEntry]:
    with factory() as s:
        return {e.pr_number: e for e in s.scalars(select(IntegrationQueueEntry))}


def test_the_second_entry_is_verified_against_the_head_the_first_produced(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    kicks: list[Any] = []
    first, second = host.open(7), host.open(8)
    _enqueue(factory, 7, first, kicks)
    _enqueue(factory, 8, second, kicks)

    _drain(factory, host)

    # 7 integrates as it was; 8 is brought up to merge-7 first, and checked there.
    assert host.merges == [(7, first), (8, "8-on-merge-7")]
    assert "8-on-merge-7" in host.checked
    entries = _entries(factory)
    assert (entries[7].state, entries[7].commit_sha) == ("integrated", "merge-7")
    assert (entries[8].state, entries[8].commit_sha) == ("integrated", "merge-8")
    assert kicks == [(WS, REPO, "main"), (WS, REPO, "main")]
    # Each step writes with a token for the one repository and these permissions.
    assert host.permissions[0] == {"contents": "write", "pull_requests": "write", "checks": "read"}


def test_while_the_first_entry_waits_the_next_is_not_processed(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    first, second = host.open(7), host.open(8)
    host.checks[first] = PENDING
    _enqueue(factory, 7, first, [])
    _enqueue(factory, 8, second, [])

    assert _step(factory, host) == "wait"
    assert _step(factory, host) == "wait"

    assert host.merges == []
    assert host.checked == [first, first]  # 8 was never looked at


@pytest.mark.parametrize(
    ("break_it", "reason"),
    [
        (lambda host, head: host.checks.__setitem__(head, FAILED), "checks_failed"),
        (lambda host, head: host.conflicts.add(7), "branch_conflicts"),
        (lambda host, head: host.prs[7].__setitem__("files", ["infra/main.tf"]), None),
    ],
    ids=["checks-fail", "conflict", "classification-changes"],
)
def test_a_failing_entry_leaves_with_its_reason_and_the_next_proceeds(
    factory: sessionmaker[Session], host: FakeHost, break_it: Any, reason: str | None
) -> None:
    first = host.open(7)
    second = host.open(8)
    host.main = "m1"  # both are now behind, so each is updated before it is integrated
    break_it(host, f"7-on-{host.main}" if reason == "checks_failed" else first)
    _enqueue(factory, 7, first, [])
    _enqueue(factory, 8, second, [])

    _drain(factory, host)

    entries = _entries(factory)
    assert entries[7].state == "left"
    assert entries[7].reason == (reason or "classification_changed")
    assert entries[8].state == "integrated"
    assert [n for n, _ in host.merges] == [8]


def test_an_entry_a_person_already_integrated_is_dropped_as_done(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    head = host.open(7)
    _enqueue(factory, 7, head, [])
    host.prs[7].update(state="closed", merged=True, merge_commit_sha="by-hand")

    assert _step(factory, host) == "next"

    entry = _entries(factory)[7]
    assert (entry.state, entry.reason, entry.commit_sha) == (
        "integrated",
        "integrated_on_host",
        "by-hand",
    )
    assert host.merges == []


def test_a_restart_after_the_host_integrated_integrates_nothing_twice(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    first, second = host.open(7), host.open(8)
    _enqueue(factory, 7, first, [])
    _enqueue(factory, 8, second, [])
    # The worker integrated 7 and died before recording it: 7 is still queued.
    host.merge_pr(REPO, 7, method="squash", expected_head=first)

    assert _step(factory, host) == "next"

    entries = _entries(factory)
    assert entries[7].state == "integrated"
    assert entries[8].state == "queued"  # kept, and processed next
    _drain(factory, host)
    assert [n for n, _ in host.merges] == [7, 8]


def test_handing_in_the_same_change_twice_queues_it_once_and_reports_its_commit(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    head = host.open(7)
    _enqueue(factory, 7, head, [])
    _drain(factory, host)
    with factory() as s:
        entry = s.scalars(select(IntegrationQueueEntry)).one()
    queue = ScfIntegrationQueue(factory, kick=lambda *a, **k: None)
    change = QueuedChange(
        workspace_id=WS,
        repository=REPO,
        target_branch="main",
        pr_number=7,
        head_sha=head,
        method="squash",
        risk_class="low",
        classification_id=entry.classification_id,
        authorisation_id=AUTHORISATION,
        workflow_run_id=None,
    )

    # ``ok`` needs the commit the host confirmed: the queue returns it, never an invented id.
    assert queue.enqueue(change) == "merge-7"
    assert len(_entries(factory)) == 1


def test_every_integration_is_audited_with_what_it_relied_on(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    head = host.open(7)
    _enqueue(factory, 7, head, [])

    _drain(factory, host)

    entry = _entries(factory)[7]
    with factory() as s:
        [row] = s.scalars(
            select(AuditLog).where(AuditLog.action == "auto_integration.integrated")
        ).all()
    assert row.details["classification_id"] == str(entry.classification_id)
    assert row.details["authorisation_id"] == str(AUTHORISATION)
    assert row.details["commit"] == "merge-7"


# --------------------------------------------------------------------------- #
# The governed run of an integrated change hears it (#614)                     #
# --------------------------------------------------------------------------- #


class Runs:
    """Records what runs are told; ``down`` while the workflow server does not answer."""

    def __init__(self) -> None:
        self.told: list[tuple[uuid.UUID, uuid.UUID, ChangeIntegrated]] = []
        self.down = False

    def __call__(
        self, session: Session, workspace: uuid.UUID, run: uuid.UUID, change: ChangeIntegrated
    ) -> None:
        if self.down:
            raise ConnectionError("no workflow server")
        self.told.append((workspace, run, change))


def _governed(factory: sessionmaker[Session], number: int) -> uuid.UUID:
    """Give the queued change the governed run that made it."""
    with factory() as s:
        project = Project(workspace_id=WS, name="Core", key="CORE")
        s.add(project)
        s.flush()
        task = Task(workspace_id=WS, project_id=project.id, key="CORE-1", title="t")
        s.add(task)
        s.flush()
        run = WorkflowRun(workspace_id=WS, task_id=task.id)
        s.add(run)
        s.flush()
        s.scalars(
            select(IntegrationQueueEntry).where(IntegrationQueueEntry.pr_number == number)
        ).one().workflow_run_id = run.id
        s.commit()
        return run.id


def _step_telling(factory: sessionmaker[Session], host: FakeHost, runs: Runs) -> Step:
    return process_queue_step(
        factory, WS, REPO, "main", host=host, rules=lambda ws, repo, branch: RULES, tell_run=runs
    )


def test_the_run_of_a_change_the_queue_integrated_is_told_it_was_by_policy(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    head = host.open(7)
    _enqueue(factory, 7, head, [])
    run_id, runs = _governed(factory, 7), Runs()

    assert _step_telling(factory, host, runs) == "next"

    [(workspace, run, change)] = runs.told
    assert (workspace, run) == (WS, run_id)
    assert (change.reason, change.actor) == ("integrated_by_policy", "system")
    assert change.details == {"pull_request": 7, "commit": "merge-7"}


def test_the_run_of_a_queued_change_a_person_merged_is_told_who(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    head = host.open(7)
    _enqueue(factory, 7, head, [])
    _governed(factory, 7)
    runs = Runs()
    host.prs[7].update(
        state="closed",
        merged=True,
        merge_commit_sha="by-hand",
        merged_by={"login": "dev", "type": "User"},
    )

    _step_telling(factory, host, runs)

    [(_, _, change)] = runs.told
    assert (change.reason, change.actor) == ("integrated_by_person", "github:dev")


def test_a_run_that_could_not_be_told_is_told_by_the_next_step(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    head = host.open(7)
    _enqueue(factory, 7, head, [])
    _governed(factory, 7)
    runs = Runs()
    runs.down = True
    with pytest.raises(ConnectionError):
        _step_telling(factory, host, runs)
    assert _entries(factory)[7].state == "queued"

    runs.down = False
    host.prs[7]["merged_by"] = {"login": "scf[bot]", "type": "Bot"}  # SCF's own app did it
    assert _step_telling(factory, host, runs) == "next"

    assert [n for n, _ in host.merges] == [7]  # integrated once
    assert [c.reason for _, _, c in runs.told] == ["integrated_by_policy"]
