"""API tests for the inbox (#389): everything in the workspace waiting on a person.

The real router over a SQLite schema (``workflow_db``) for runs, interventions and
per-member state, and an in-memory approval service, as ``test_approvals`` composes it.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from scf_api.deps import Principal
from scf_api.main import create_app
from scf_api.observability.redaction import redact_mapping
from scf_api.routers.observability import get_observability_analytics_service
from scf_api.services.approval_service import build_gate_registry, get_approval_service
from scf_api.services.observability_analytics_service import build_analytics_service
from scf_approval import (
    ApprovalAuthorizer,
    ApprovalService,
    InMemoryActivityBus,
    InMemoryApprovalRepository,
)
from scf_approval.providers import InMemoryGrantStore
from scf_contracts import UserRole
from scf_db.models import (
    AgentRun,
    ChangeOutcome,
    KnowledgeSource,
    KnowledgeSyncRun,
    RunIntervention,
    WorkflowRun,
    Workspace,
)
from scf_db.models.enums import RunStatus
from scf_db.models.world import WorldDocument, WorldJob, WorldProposal
from scf_workflow.temporal.ids import agent_run_id
from scf_world.documents import LIMIT_REACHED
from scf_world.jobs import set_upkeep_limit

# The tests dir is not an importable package: these mirror conftest.
TEST_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
TEST_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
OTHER_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b3")
#: Raises the approval requests: a person never decides their own.
PRODUCER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b4")
OTHER_WORKSPACE = uuid.UUID("00000000-0000-0000-0000-0000000000f9")
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


@pytest.fixture
def service() -> ApprovalService:
    return ApprovalService(
        InMemoryApprovalRepository(),
        build_gate_registry(InMemoryGrantStore()),
        ApprovalAuthorizer(),
        events=InMemoryActivityBus(),
        redactor=redact_mapping,
    )


@pytest.fixture
def make_client(
    authenticate_app: Callable[..., FastAPI], service: ApprovalService, workflow_db: Any
) -> Iterator[Callable[..., TestClient]]:
    stack: list[TestClient] = []

    def _make(
        user_id: uuid.UUID = TEST_USER_ID,
        workspace_id: uuid.UUID = TEST_WORKSPACE_ID,
        role: UserRole = UserRole.ADMIN,
        auth_method: str = "test",
    ) -> TestClient:
        app = workflow_db.install(create_app())
        principal = Principal(
            user_id=user_id,
            workspace_id=workspace_id,
            role=role,
            auth_method=auth_method,
            scopes=["*"],
            decides=True,
        )
        authenticate_app(app, principal)
        app.dependency_overrides[get_approval_service] = lambda: service
        app.dependency_overrides[get_observability_analytics_service] = lambda: (
            build_analytics_service(workflow_db.factory)
        )
        client = TestClient(app)
        client.__enter__()
        stack.append(client)
        return client

    yield _make
    for client in stack:
        client.__exit__(None, None, None)


def _approval(client: TestClient, title: str = "Promote to production") -> str:
    resp = client.post(
        "/approvals",
        json={
            "gate_type": "deploy",
            "subject_type": "changeset",
            "subject_id": str(uuid.uuid4()),
            "title": title,
        },
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _run(
    workflow_db: Any,
    *,
    workspace_id: uuid.UUID = TEST_WORKSPACE_ID,
    status: RunStatus = RunStatus.ESCALATED,
    state: str = "executing",
    context: dict[str, Any] | None = None,
    at: datetime = T0,
) -> uuid.UUID:
    task_id = workflow_db.seed_task(workspace_id)
    with workflow_db.factory() as s:
        run = WorkflowRun(
            workspace_id=workspace_id,
            task_id=task_id,
            status=status,
            current_state=state,
            context=context or {},
            created_at=at,
            updated_at=at,
            completed_at=at if status == RunStatus.FAILED else None,
        )
        s.add(run)
        s.commit()
        return run.id


def _update(workflow_db: Any, run_id: uuid.UUID, **values: Any) -> None:
    with workflow_db.factory() as s:
        run = s.get(WorkflowRun, run_id)
        assert run is not None
        for name, value in values.items():
            setattr(run, name, value)
        s.commit()


def _review(workflow_db: Any, *, at: datetime) -> tuple[uuid.UUID, uuid.UUID]:
    """A run whose pull request got ``changes_requested``: (agent run, intervention)."""
    run_id = _run(workflow_db, status=RunStatus.RUNNING, state="awaiting_review")
    with workflow_db.factory() as s:
        workflow_run = s.get(WorkflowRun, run_id)
        assert workflow_run is not None
        agent = AgentRun(
            workspace_id=TEST_WORKSPACE_ID,
            workflow_run_id=run_id,
            task_id=workflow_run.task_id,
            status=RunStatus.SUCCEEDED,
            created_at=at - timedelta(minutes=30),  # the attempt the review answers
        )
        s.add(agent)
        s.flush()
        review = RunIntervention(
            workspace_id=TEST_WORKSPACE_ID,
            agent_run_id=agent.id,
            kind="review_changes_requested",
            source_key="review:77",
            occurred_at=at,
        )
        s.add(review)
        s.commit()
        return agent.id, review.id


def _ids(client: TestClient, **query: Any) -> list[str]:
    resp = client.get("/inbox", params=query)
    assert resp.status_code == 200, resp.text
    return [item["id"] for item in resp.json()["items"]]


def test_the_inbox_gathers_the_kinds_by_urgency_then_age_in_the_callers_workspace(
    make_client: Callable[..., TestClient], workflow_db: Any
) -> None:
    """Criterion 1: kinds, fields, order, paging, approvals as /approvals has them,
    never another workspace's items."""
    client = make_client()
    approval_id = _approval(make_client(user_id=PRODUCER_ID))
    parked = _run(
        workflow_db,
        context={"parked": {"state": "review", "visit": 1, "reason": "budget_exhausted"}},
        at=T0 - timedelta(hours=4),
    )
    failed = _run(
        workflow_db,
        status=RunStatus.FAILED,
        state="failed",
        context={"last_event": "checks_failed"},
        at=T0 - timedelta(hours=3),
    )
    waiting = _run(
        workflow_db,
        state="needs_human_input",
        context={"transitions": [{"payload": {"reason": "verifier_not_configured"}}]},
        at=T0 - timedelta(hours=2),
    )
    _, review = _review(workflow_db, at=T0 - timedelta(hours=1))
    _run(workflow_db, workspace_id=OTHER_WORKSPACE, state="needs_human_input")
    _approval(make_client(workspace_id=OTHER_WORKSPACE), "Theirs")

    body = client.get("/inbox").json()

    by_kind = {item["kind"]: item for item in body["items"]}
    assert list(by_kind) == [
        "run_parked",
        "run_needs_input",
        "changes_requested",
        "approval",
        "run_failed",  # nothing waits on it
    ]
    assert by_kind["run_parked"]["id"] == f"run:{parked}:review.1"
    assert by_kind["run_parked"]["reason"] == "budget_exhausted"
    assert by_kind["run_failed"]["id"].startswith(f"run:{failed}:")
    assert by_kind["run_failed"]["reason"] == "checks_failed"
    assert by_kind["run_needs_input"]["id"].startswith(f"run:{waiting}:")
    assert by_kind["run_needs_input"]["reason"] == "verifier_not_configured"
    assert by_kind["changes_requested"]["id"] == f"review:{review}"
    assert by_kind["approval"]["id"] == f"approval:{approval_id}"
    assert by_kind["approval"]["link"] == f"/approvals?id={approval_id}"
    for item in body["items"]:
        assert set(item) == {
            "id",
            "kind",
            "exception",
            "title",
            "reason",
            "urgency",
            "waiting_since",
            "link",
            "state",
        }
        assert item["state"] == "open" and item["link"].startswith("/")
    mine = client.get("/approvals", params={"mine": "true", "status": "pending"}).json()
    assert [f"approval:{a['id']}" for a in mine] == [
        i["id"] for i in body["items"] if i["kind"] == "approval"
    ]

    first = client.get("/inbox", params={"limit": 2}).json()
    rest = client.get("/inbox", params={"limit": 10, "cursor": first["next_cursor"]}).json()
    assert [i["id"] for i in first["items"] + rest["items"]] == [i["id"] for i in body["items"]]
    assert rest["next_cursor"] is None


def test_an_item_leaves_when_its_source_resolves(
    make_client: Callable[..., TestClient], workflow_db: Any
) -> None:
    """Criterion 2: approval decided, run resumed, cancelled or succeeded, a failed
    run's task started again, a new commit after changes requested."""
    client = make_client()
    approval_id = _approval(make_client(user_id=PRODUCER_ID))
    parked = _run(workflow_db, context={"parked": {"state": "review", "visit": 1}})
    waiting = _run(workflow_db, state="needs_human_input")
    cancelled = _run(workflow_db, state="needs_human_input")
    failed = _run(workflow_db, status=RunStatus.FAILED, state="failed")
    agent_id, _ = _review(workflow_db, at=T0)
    assert len(_ids(client)) == 6

    decided = client.post(f"/approvals/{approval_id}/decision", json={"decision": "approve"})
    assert decided.status_code == 200, decided.text
    _update(workflow_db, parked, context={})  # resumed: the station no longer parks
    _update(workflow_db, waiting, status=RunStatus.SUCCEEDED, current_state="merged")
    _update(workflow_db, cancelled, status=RunStatus.CANCELLED)
    with workflow_db.factory() as s:
        task_id = s.get(WorkflowRun, failed).task_id  # type: ignore[union-attr]
        s.add(
            WorkflowRun(
                workspace_id=TEST_WORKSPACE_ID,
                task_id=task_id,
                status=RunStatus.RUNNING,
                created_at=T0 + timedelta(minutes=5),
            )
        )
        s.add(
            RunIntervention(
                workspace_id=TEST_WORKSPACE_ID,
                agent_run_id=agent_id,
                kind="foreign_commit",
                source_key="commit:" + "a" * 40,
                occurred_at=T0 + timedelta(minutes=1),
            )
        )
        s.commit()

    assert _ids(client) == []


def test_a_closed_pull_request_or_a_new_attempt_answers_requested_changes(
    make_client: Callable[..., TestClient], workflow_db: Any
) -> None:
    client = make_client()
    closed, _ = _review(workflow_db, at=T0)
    retried, _ = _review(workflow_db, at=T0)
    with workflow_db.factory() as s:
        s.add(
            ChangeOutcome(
                workspace_id=TEST_WORKSPACE_ID,
                agent_run_id=closed,
                repo_full_name="acme/app",
                pr_number=1,
                outcome="closed",
                outcome_at=T0 + timedelta(minutes=1),
            )
        )
        builder = s.get(AgentRun, retried)
        assert builder is not None
        s.add(
            AgentRun(
                workspace_id=TEST_WORKSPACE_ID,
                workflow_run_id=builder.workflow_run_id,
                task_id=builder.task_id,
                status=RunStatus.RUNNING,
                created_at=T0 + timedelta(minutes=2),
            )
        )
        s.commit()

    assert _ids(client) == []


def test_a_mark_hides_an_item_for_the_caller_only(
    make_client: Callable[..., TestClient], workflow_db: Any
) -> None:
    """Criteria 3 and 4: done or dismissed for the caller; include=dismissed shows it;
    the count follows; a mark for an item whose source is gone is ignored."""
    mine, theirs = make_client(), make_client(user_id=OTHER_USER_ID)
    first = _run(workflow_db, state="needs_human_input")
    _run(workflow_db, state="needs_human_input", at=T0 + timedelta(minutes=1))
    [item, other] = _ids(mine)
    assert mine.get("/inbox/count").json() == {"count": 2}

    resp = mine.put(f"/inbox/items/{item}/state", json={"state": "dismissed"})
    assert resp.status_code == 204, resp.text

    assert _ids(mine) == [other]
    assert mine.get("/inbox/count").json() == {"count": 1}
    assert _ids(theirs) == [item, other]
    assert theirs.get("/inbox/count").json() == {"count": 2}
    shown = mine.get("/inbox", params={"include": "dismissed"}).json()["items"]
    assert [(i["id"], i["state"]) for i in shown] == [(item, "dismissed"), (other, "open")]
    assert mine.put(f"/inbox/items/{other}/state", json={"state": "done"}).status_code == 204
    assert mine.get("/inbox/count").json() == {"count": 0}

    for hidden in (item, other):  # the mark taken back
        assert mine.put(f"/inbox/items/{hidden}/state", json={"state": "open"}).status_code == 204
    assert _ids(mine) == [item, other]
    assert mine.get("/inbox/count").json() == {"count": 2}

    _update(workflow_db, first, status=RunStatus.SUCCEEDED)
    assert item not in _ids(mine, include="dismissed")
    assert mine.put(f"/inbox/items/{item}/state", json={"state": "done"}).status_code == 404
    assert mine.put("/inbox/items/run:nope/state", json={"state": "hidden"}).status_code == 422


def test_each_item_names_why_it_needs_a_person(
    make_client: Callable[..., TestClient], workflow_db: Any
) -> None:
    """#625: the typed reason the inbox groups by, and a run that escalated on its own."""
    client = make_client()
    _approval(make_client(user_id=PRODUCER_ID))
    _run(workflow_db, context={"parked": {"state": "x", "visit": 1, "reason": "budget_exhausted"}})
    stop = {"to_state": "needs_human_input", "event": "low_confidence"}
    for reason in ("out_of_scope: a.py", "reviewer_unavailable", "something else"):
        _run(
            workflow_db,
            state="needs_human_input",
            context={"transitions": [{**stop, "payload": {"reason": reason}}]},
        )
    _run(workflow_db, status=RunStatus.FAILED, state="failed", context={"start_error": "no"})
    _review(workflow_db, at=T0)
    task_id = workflow_db.seed_task(TEST_WORKSPACE_ID)
    with workflow_db.factory() as s:
        s.add(
            AgentRun(
                workspace_id=TEST_WORKSPACE_ID,
                task_id=task_id,
                status=RunStatus.ESCALATED,
                output={"error": "no acceptance criterion proven", "stop_reason": "unproven"},
            )
        )
        s.commit()

    items = client.get("/inbox").json()["items"]
    assert sorted((i["kind"], i["exception"]) for i in items) == [
        ("approval", "deploy_approval"),
        ("changes_requested", "changes_requested"),
        ("run_failed", "run_failed"),
        ("run_needs_input", "needs_human_input"),
        ("run_needs_input", "out_of_scope"),
        ("run_needs_input", "reviewer_unavailable"),
        ("run_needs_input", "unproven"),
        ("run_parked", "spend_cap"),
    ]
    [alone] = [i for i in items if i["exception"] == "unproven"]
    assert (alone["urgency"], alone["reason"]) == ("blocking", "no acceptance criterion proven")


def test_a_run_no_agent_can_run_on_is_in_the_inbox_until_it_is_released(
    make_client: Callable[..., TestClient], workflow_db: Any
) -> None:
    """#793: the reason it is held, and a link to the page that says so too."""
    client = make_client()
    held = {"policy_not_loaded": "no_checks_declared", "preconditions_unmet": ["policy_loaded"]}
    run_id = _run(workflow_db, status=RunStatus.RUNNING, state="task_ready", context=held)
    _run(workflow_db, status=RunStatus.RUNNING, state="task_ready")  # not held
    _run(workflow_db, status=RunStatus.RUNNING, state="spec_review", context=held)  # at its gate
    _run(workflow_db, workspace_id=OTHER_WORKSPACE, state="task_ready", context=held)

    [item] = client.get("/inbox").json()["items"]

    assert item["kind"] == "run_needs_input"
    assert "declares no checks" in item["reason"]
    assert item["exception"] == "no_tests_command"  # (#625)
    assert item["link"] == f"/runs/{agent_run_id(run_id)}"

    released = {"policy_not_loaded": None, "preconditions_unmet": []}
    _update(workflow_db, run_id, context=released)
    assert client.get("/inbox").json()["items"] == []


# --- the world model (#771) ----------------------------------------------------- #


def _suggested(workflow_db: Any, workspace_id: uuid.UUID, at: datetime, *kinds: str) -> None:
    with workflow_db.factory() as s:
        for kind in kinds:
            s.add(
                WorldProposal(
                    workspace_id=workspace_id,
                    kind=kind,
                    payload={},
                    proposer_kind="agent",
                    proposer="a",
                    created_at=at,
                )
            )
        s.commit()


def test_waiting_suggestions_are_one_item_for_people_who_may_decide(
    make_client: Callable[..., TestClient], workflow_db: Any
) -> None:
    person = make_client(auth_method="session_jwt")
    assert person.get("/inbox").json()["items"] == []
    _suggested(workflow_db, OTHER_WORKSPACE, T0, "fact")
    _suggested(workflow_db, TEST_WORKSPACE_ID, T0, "fact", "withdraw", "merge", "link")

    [item] = person.get("/inbox").json()["items"]
    assert (item["kind"], item["exception"], item["link"], item["waiting_since"]) == (
        "world_review",
        "world_review",
        "/world?tab=proposals",
        "2026-12-01T09:00:00Z",
    )
    assert item["reason"] == "2 suggestions, 1 duplicate and 1 word to link"

    # A viewer and a key may not decide, so it isn't theirs.
    viewer = make_client(auth_method="session_jwt", role=UserRole.VIEWER)
    assert viewer.get("/inbox").json()["items"] == []
    assert make_client(auth_method="api_key").get("/inbox").json()["items"] == []

    # One that was hidden stays away until another day brings more.
    path = f"/inbox/items/{item['id']}/state"
    assert person.put(path, json={"state": "done"}).status_code in (200, 204)
    _suggested(workflow_db, TEST_WORKSPACE_ID, T0 + timedelta(hours=1), "fact")
    assert "open" not in {i["state"] for i in person.get("/inbox").json()["items"]}
    _suggested(workflow_db, TEST_WORKSPACE_ID, T0 + timedelta(days=1), "fact")
    [again] = person.get("/inbox").json()["items"]
    assert (again["state"], again["reason"]) == (
        "open",
        "4 suggestions, 1 duplicate and 1 word to link",
    )


def test_nobody_is_asked_about_their_own_suggestions(
    make_client: Callable[..., TestClient], workflow_db: Any
) -> None:
    _suggested(workflow_db, TEST_WORKSPACE_ID, T0, "fact", "merge")
    with workflow_db.factory() as s:
        for row, kind in zip(s.scalars(select(WorldProposal)), ("agent", "person"), strict=True):
            row.proposer, row.proposer_kind = str(TEST_USER_ID), kind
        s.commit()
    [mine] = make_client(auth_method="session_jwt").get("/inbox").json()["items"]
    assert mine["reason"] in ("1 suggestion", "1 duplicate"), "what an agent of theirs suggested"
    other = make_client(user_id=uuid.uuid4(), auth_method="session_jwt")
    assert other.get("/inbox").json()["items"][0]["reason"] == "1 suggestion and 1 duplicate"


def test_the_workspaces_stopped_limit_alerts_an_admin_once_a_day(
    make_client: Callable[..., TestClient], workflow_db: Any
) -> None:
    workflow_db.seed_task()  # and its workspace
    with workflow_db.factory() as s:
        for kind in ("link", "opinion"):
            s.add(
                WorldJob(
                    workspace_id=TEST_WORKSPACE_ID,
                    kind=kind,
                    dirty_at=T0,
                    error=LIMIT_REACHED,
                    next_attempt_at=datetime(2026, 7, 2, tzinfo=UTC),
                )
            )
        s.commit()
    admin = make_client()
    assert admin.get("/inbox").json()["items"] == [], "it is switched off"
    with workflow_db.factory() as s:
        set_upkeep_limit(s.get_one(Workspace, TEST_WORKSPACE_ID), 5)
        s.commit()
    [item] = admin.get("/inbox").json()["items"]
    assert (item["id"], item["kind"], item["link"]) == (
        "world_alert:upkeep:2026-07-01",
        "world_alert",
        "/knowledge/jobs",
    )
    assert item["reason"] == "Waiting: Link words to the vocabulary, Get opinions on suggestions"
    assert make_client(role=UserRole.MEMBER).get("/inbox").json()["items"] == []


def test_a_stopped_source_and_a_failing_one_each_alert_an_admin_once(
    make_client: Callable[..., TestClient], workflow_db: Any
) -> None:
    with workflow_db.factory() as s:
        sources = [
            KnowledgeSource(
                workspace_id=TEST_WORKSPACE_ID,
                kind="repo",
                name=name,
                uri=name,
                config={"world": {"pages_per_day": 5}},
            )
            for name in ("Handbook", "Wiki", "Fine")
        ]
        s.add_all(sources)
        s.flush()
        for n in range(2):
            s.add(
                WorldDocument(
                    workspace_id=TEST_WORKSPACE_ID,
                    knowledge_source_id=sources[0].id,
                    source_ref=f"{n}.md",
                    version=1,
                    content_hash="a",
                    text="t",
                    status="waiting",
                    error=LIMIT_REACHED,
                    next_attempt_at=T0 + timedelta(days=1),
                )
            )
        wiki, fine = sources[1].id, sources[2].id
        s.commit()

    def sync(source: uuid.UUID, hours: int, status: RunStatus) -> uuid.UUID:
        with workflow_db.factory() as s:
            run = KnowledgeSyncRun(
                workspace_id=TEST_WORKSPACE_ID,
                knowledge_source_id=source,
                status=status,
                error="no answer" if status is RunStatus.FAILED else None,
                created_at=T0 + timedelta(hours=hours),
            )
            s.add(run)
            s.commit()
            return run.id

    failed, good = RunStatus.FAILED, RunStatus.SUCCEEDED
    for hours, status in enumerate((failed, failed, good, failed, failed)):
        sync(fine, hours, status)
    sync(wiki, 0, good)
    first = sync(wiki, 1, failed)
    sync(wiki, 2, failed)
    client = make_client()

    def alerts() -> list[dict[str, Any]]:
        items = client.get("/inbox").json()["items"]
        assert {i["kind"] for i in items} <= {"world_alert"}
        return [i for i in items if i["state"] == "open"]

    [limit] = alerts()  # a source fails for the third time in a row before it is reported
    assert (limit["title"], limit["reason"], limit["link"]) == (
        "Handbook reached its daily limit",
        "2 documents wait to be read",
        "/knowledge/jobs",
    )
    sync(wiki, 3, failed)
    by_title = {i["title"]: i for i in alerts()}
    assert set(by_title) == {"Handbook reached its daily limit", "Wiki keeps failing to sync"}
    wiki_alert = by_title["Wiki keeps failing to sync"]
    assert (wiki_alert["id"], wiki_alert["reason"]) == (f"world_alert:sync:{first}", "no answer")

    # The next failure is the same alert, so one that was put away stays away.
    path = f"/inbox/items/{wiki_alert['id']}/state"
    assert client.put(path, json={"state": "done"}).status_code in (200, 204)
    sync(wiki, 4, failed)
    assert [i["id"] for i in alerts()] == [limit["id"]]
    # It starts anew after a sync that went well.
    sync(wiki, 5, good)
    for hours in (6, 7, 8):
        sync(wiki, hours, failed)
    assert "Wiki keeps failing to sync" in {i["title"] for i in alerts()}

    member = make_client(role=UserRole.MEMBER)
    assert member.get("/inbox").json()["items"] == []
