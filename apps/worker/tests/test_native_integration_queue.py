"""The repository host's own merge queue behind the integration queue interface (#259).

Hermetic: in-memory SQLite, a fake host with a merge queue, and for the write-path
test the real ``GitHubClient`` over an ``httpx.MockTransport``; no network.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services.automation_actions import AUTO_INTEGRATION_SUBJECT
from scf_contracts import RiskClass, RiskEvaluation, RiskRule, RiskRules
from scf_db.base import Base
from scf_db.models import ApprovalRequest, AuditLog, IntegrationQueueEntry, User, Workspace
from scf_db.models.enums import ApprovalGate, ApprovalStatus
from scf_db.risk_repository import RiskRepository
from scf_integrations import GitHubClient, GitHubError, GitHubRefusedError
from scf_worker.tasks.integration_queue import (
    NativeIntegrationQueue,
    QueuedChange,
    ScfIntegrationQueue,
    Step,
    process_queue_step,
    queue_for,
    select_queue,
)

WS = uuid.UUID("00000000-0000-0000-0000-000000000259")
REPO = "acme/app"
HEAD = "h" * 40
RULES = RiskRules(
    enforcement="enforcing",
    default=RiskClass.LOW,
    derive=[RiskRule(paths=["infra/**"], risk_class=RiskClass.HIGH)],
)


class FakeHost:
    """A host whose ``main`` requires its merge queue, with pull requests by number."""

    def __init__(self, *, native: bool = True) -> None:
        self.native = native
        self.prs: dict[int, dict[str, Any]] = {}
        self.enqueued: list[tuple[int, str]] = []
        self.dequeued: list[int] = []
        self.permissions: list[dict[str, str]] = []
        self.refuse: str | None = None

    def open(self, number: int, head: str = HEAD, files: list[str] | None = None) -> None:
        self.prs[number] = {
            "id": f"PR_{number}",
            "head": head,
            "open": True,
            "state": "removed",
            "commit": None,
            "reason": None,
            "files": files or ["app/widget.py"],
        }

    def __call__(self, workspace_id: uuid.UUID, repo: str, permissions: dict[str, str]) -> Any:
        self.permissions.append(permissions)
        return self

    def native_queue_enabled(self, repo: str, branch: str) -> bool:
        return self.native and branch == "main"

    def merge_queue_state(self, repo: str, number: int) -> dict[str, Any]:
        pr = self.prs[number]
        return {k: pr[k] for k in ("id", "head", "open", "state", "commit", "reason")}

    def enqueue_pr(self, pull_request_id: str, *, expected_head: str, repo: str) -> None:
        [(number, pr)] = [(n, p) for n, p in self.prs.items() if p["id"] == pull_request_id]
        if self.refuse or pr["head"] != expected_head:
            raise GitHubRefusedError(self.refuse or "Head sha didn't match expected")
        self.enqueued.append((number, expected_head))
        pr["state"] = "queued"

    def dequeue_pr(self, pull_request_id: str, *, repo: str) -> None:
        [(number, pr)] = [(n, p) for n, p in self.prs.items() if p["id"] == pull_request_id]
        self.dequeued.append(number)
        pr.update(state="removed", reason="DEQUEUED")

    def integrate(self, number: int, commit: str = "merge-7") -> None:
        self.prs[number].update(state="integrated", commit=commit, open=False)

    def list_pr_files(self, repo: str, number: int) -> list[dict[str, Any]]:
        return [{"filename": f, "additions": 1, "deletions": 0} for f in self.prs[number]["files"]]

    # SCF's own queue's calls: the native queue must never make them.
    def update_pr_branch(self, *a: Any, **k: Any) -> None:
        raise AssertionError("the native queue does not update the branch")

    def merge_pr(self, *a: Any, **k: Any) -> str:
        raise AssertionError("the native queue does not integrate directly")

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
    fake = FakeHost()
    fake.open(7)
    return fake


def _opt_in(factory: sessionmaker[Session], status: ApprovalStatus) -> uuid.UUID:
    with factory() as s:
        person = s.scalars(select(User)).first()
        if person is None:
            person = User(workspace_id=WS, email="owner@acme.test", name="Owner")
            s.add(person)
            s.flush()
        row = ApprovalRequest(
            workspace_id=WS,
            subject_type=AUTO_INTEGRATION_SUBJECT,
            gate=ApprovalGate.AUTOMATION_ACTION,
            status=status,
            payload={"repository": REPO},
            decided_by_id=person.id,
            decided_at=datetime.now(UTC),
        )
        s.add(row)
        s.commit()
        return row.id


def _change(factory: sessionmaker[Session], head: str = HEAD) -> QueuedChange:
    with factory() as s:
        classification = RiskRepository(s).record_classification(
            WS,
            RiskEvaluation(derived_class=RiskClass.LOW, final_class=RiskClass.LOW),
            commit_sha=head,
            signals={},
            enforcement_mode="enforcing",
        )
        s.commit()
    return QueuedChange(
        workspace_id=WS,
        repository=REPO,
        target_branch="main",
        pr_number=7,
        head_sha=head,
        method="squash",
        risk_class="low",
        classification_id=classification.id,
        authorisation_id=_opt_in(factory, ApprovalStatus.APPROVED),
        workflow_run_id=None,
    )


def _native(factory: sessionmaker[Session]) -> NativeIntegrationQueue:
    return NativeIntegrationQueue(factory, kick=lambda *a, **k: None)


def _step(factory: sessionmaker[Session], host: Any) -> Step:
    return process_queue_step(
        factory, WS, REPO, "main", host=host, rules=lambda ws, repo, branch: RULES
    )


def _entry(factory: sessionmaker[Session]) -> IntegrationQueueEntry:
    with factory() as s:
        return s.scalars(select(IntegrationQueueEntry)).one()


def _audits(factory: sessionmaker[Session], action: str) -> list[AuditLog]:
    with factory() as s:
        return list(s.scalars(select(AuditLog).where(AuditLog.action == action)))


# --------------------------------------------------------------------------- #
# Criterion 4: which queue a repository and target branch use                  #
# --------------------------------------------------------------------------- #


class NoQueueHost:
    """A host client with no way to tell whether it has a native queue."""

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ("make_host", "branch", "expected"),
    [
        (lambda: FakeHost(), "main", NativeIntegrationQueue),
        (lambda: FakeHost(), "release", ScfIntegrationQueue),
        (lambda: FakeHost(native=False), "main", ScfIntegrationQueue),
        (lambda: lambda ws, repo, permissions: NoQueueHost(), "main", ScfIntegrationQueue),
    ],
    ids=["native", "branch-without-queue", "host-without-queue", "client-without-method"],
)
def test_the_selection_asks_the_host_about_the_branch(
    factory: sessionmaker[Session], make_host: Any, branch: str, expected: type
) -> None:
    queue = select_queue(WS, REPO, branch, host=make_host(), session_factory=factory)

    assert type(queue) is expected


def test_the_selection_reads_with_a_read_only_token(factory: sessionmaker[Session]) -> None:
    fake = FakeHost()
    select_queue(WS, REPO, "main", host=fake, session_factory=factory)

    assert fake.permissions == [{"contents": "read", "pull_requests": "read", "checks": "read"}]


def test_a_host_that_cannot_be_asked_chooses_no_queue(factory: sessionmaker[Session]) -> None:
    class Unreachable(FakeHost):
        def native_queue_enabled(self, repo: str, branch: str) -> bool:
            raise GitHubError("Resource not accessible by integration", status_code=403)

    queue = queue_for(REPO, session_factory=factory, host=Unreachable())

    with pytest.raises(RuntimeError, match="Resource not accessible by integration"):
        queue.enqueue(_change(factory))
    with factory() as s:
        assert s.scalars(select(IntegrationQueueEntry)).all() == []


# --------------------------------------------------------------------------- #
# Criterion 5: the only write is adding the pull request to the host's queue   #
# --------------------------------------------------------------------------- #


def test_the_only_write_request_is_the_one_that_adds_to_the_queue(
    factory: sessionmaker[Session],
) -> None:
    sent: list[httpx.Request] = []
    queued: list[bool] = []

    def github(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.url.path.endswith("/rules/branches/main"):
            return httpx.Response(200, json=[{"type": "merge_queue", "parameters": {}}])
        query = json.loads(request.content)["query"]
        if "enqueuePullRequest" in query:
            queued.append(True)
            return httpx.Response(200, json={"data": {"enqueuePullRequest": {}}})
        pr = {
            "id": "PR_7",
            "state": "OPEN",
            "merged": False,
            "headRefOid": HEAD,
            "mergeCommit": None,
            "mergeQueueEntry": {"state": "QUEUED"} if queued else None,
            "timelineItems": {"nodes": []},
        }
        return httpx.Response(200, json={"data": {"repository": {"pullRequest": pr}}})

    def client(ws: uuid.UUID, repo: str, permissions: dict[str, str]) -> GitHubClient:
        return GitHubClient(token="ghs_test", transport=httpx.MockTransport(github))

    queue = queue_for(REPO, session_factory=factory, host=client)
    assert queue.enqueue(_change(factory)) is None  # rules read; entry recorded
    assert _step(factory, client) == "wait"  # handed to the host's queue
    assert _step(factory, client) == "wait"  # still there

    writes = [
        r
        for r in sent
        if r.method != "GET" and not json.loads(r.content)["query"].startswith("query")
    ]
    [write] = writes
    assert "enqueuePullRequest" in json.loads(write.content)["query"]
    assert json.loads(write.content)["variables"] == {"id": "PR_7", "head": HEAD}
    assert not [r for r in sent if r.method in ("PUT", "PATCH", "DELETE")]


# --------------------------------------------------------------------------- #
# Criterion 6: queued, then ok only on the host's word; removed is an error    #
# --------------------------------------------------------------------------- #


def test_ok_with_the_commit_only_after_the_host_integrated_it(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    change = _change(factory)
    queue = _native(factory)
    assert queue.enqueue(change) is None  # the action reports ``queued``

    assert _step(factory, host) == "wait"
    assert host.enqueued == [(7, HEAD)]
    assert _entry(factory).state == "in_host_queue"
    assert queue.enqueue(change) is None  # still ``queued`` while in the host's queue

    host.integrate(7, "merge-7")
    assert _step(factory, host) == "next"

    entry = _entry(factory)
    assert (entry.state, entry.reason, entry.commit_sha) == ("integrated", "integrated", "merge-7")
    assert queue.enqueue(change) == "merge-7"  # ``ok`` with the host's commit


def test_a_pull_request_the_host_removed_leaves_with_its_reason_and_an_error(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    change = _change(factory)
    queue = _native(factory)
    queue.enqueue(change)
    _step(factory, host)
    host.prs[7].update(state="removed", reason="CI_FAILURE")

    assert _step(factory, host) == "next"

    entry = _entry(factory)
    assert (entry.state, entry.reason) == ("left", "removed_by_host: CI_FAILURE")
    with pytest.raises(RuntimeError, match="CI_FAILURE"):
        queue.enqueue(change)


def test_a_pull_request_a_person_integrated_is_done(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    _native(factory).enqueue(_change(factory))
    host.integrate(7, "by-hand")

    assert _step(factory, host) == "next"

    entry = _entry(factory)
    assert (entry.state, entry.reason, entry.commit_sha) == (
        "integrated",
        "integrated_on_host",
        "by-hand",
    )
    assert host.enqueued == []


# --------------------------------------------------------------------------- #
# Criterion 7: handed in at the checked head; a moved head is evaluated again  #
# --------------------------------------------------------------------------- #


def test_a_moved_head_is_refused_recorded_and_evaluated_again(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    _native(factory).enqueue(_change(factory))
    host.prs[7]["head"] = "moved" * 8  # a push after the change was found eligible

    assert _step(factory, host) == "wait"

    entry = _entry(factory)
    assert entry.state == "queued"
    assert entry.reason is not None and entry.reason.startswith("host_refused:")
    assert entry.head_sha == "moved" * 8  # reclassified on the new head, same class
    [refused] = _audits(factory, "auto_integration.refused")
    assert refused.details["head"] == HEAD
    assert host.enqueued == []

    assert _step(factory, host) == "wait"
    assert host.enqueued == [(7, "moved" * 8)]


def test_a_moved_head_of_another_class_leaves_the_queue(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    _native(factory).enqueue(_change(factory))
    host.prs[7].update(head="moved" * 8, files=["infra/main.tf"])

    assert _step(factory, host) == "next"

    assert (_entry(factory).state, _entry(factory).reason) == ("left", "classification_changed")
    assert host.enqueued == []


def test_a_refusal_at_an_unmoved_head_leaves_with_the_hosts_reason(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    _native(factory).enqueue(_change(factory))
    host.refuse = "Pull request is not mergeable"

    assert _step(factory, host) == "next"

    entry = _entry(factory)
    assert (entry.state, entry.reason) == ("left", "host_refused: Pull request is not mergeable")


# --------------------------------------------------------------------------- #
# Criterion 8: a restart sends no second request                               #
# --------------------------------------------------------------------------- #


def test_a_restart_after_handing_it_in_sends_nothing_again(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    _native(factory).enqueue(_change(factory))
    # The worker handed it in and died before recording it: the entry still reads queued.
    host.enqueue_pr("PR_7", expected_head=HEAD, repo=REPO)

    assert _step(factory, host) == "wait"
    assert _step(factory, host) == "wait"

    assert host.enqueued == [(7, HEAD)]  # only the one before the restart
    assert _entry(factory).state == "in_host_queue"


# --------------------------------------------------------------------------- #
# Criterion 9: a revoked authorisation takes the entry out of the host's queue #
# --------------------------------------------------------------------------- #


def test_revoking_the_authorisation_removes_the_entry_from_the_hosts_queue(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    _native(factory).enqueue(_change(factory))
    _step(factory, host)
    _opt_in(factory, ApprovalStatus.REJECTED)

    assert _step(factory, host) == "next"

    assert host.dequeued == [7]
    assert (_entry(factory).state, _entry(factory).reason) == ("left", "authorisation_revoked")


# --------------------------------------------------------------------------- #
# Criterion 10: the audit names what it relied on and which queue              #
# --------------------------------------------------------------------------- #


def test_the_audit_names_the_classification_authorisation_and_queue(
    factory: sessionmaker[Session], host: FakeHost
) -> None:
    change = _change(factory)
    _native(factory).enqueue(change)
    _step(factory, host)
    host.integrate(7)
    _step(factory, host)

    [row] = _audits(factory, "auto_integration.integrated")
    assert row.details["classification_id"] == str(change.classification_id)
    assert row.details["authorisation_id"] == str(change.authorisation_id)
    assert row.details["queue"] == "native"
    assert row.details["commit"] == "merge-7"
