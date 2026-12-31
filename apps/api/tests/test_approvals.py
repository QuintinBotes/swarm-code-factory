"""API tests for the F36 unified approvals router (``/approvals``).

Exercises the real handlers against a fresh ``scf_approval.ApprovalService``
(in-memory repository, real deploy + policy_override providers, real
authorizer, recording bus) injected via DI — the same composition the
process-wide singleton performs.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import scf_api.db
from scf_api.db import get_db
from scf_api.deps import Principal
from scf_api.main import create_app
from scf_api.observability.redaction import redact_mapping
from scf_api.services.approval_service import (
    build_gate_registry,
    get_approval_service,
    requester_may_decide,
    runner_owners,
)
from scf_api.settings import get_settings
from scf_approval import (
    ApprovalAuthorizer,
    ApprovalService,
    InMemoryActivityBus,
    InMemoryApprovalRepository,
)
from scf_approval.models import GateType
from scf_approval.providers import InMemoryGrantStore, action_fingerprint
from scf_contracts import UserRole
from scf_db.models import (
    AgentRun,
    AuditLog,
    ExternalRun,
    ExternalRunner,
    Project,
    Task,
    User,
    WorkflowRun,
    Workspace,
)

OTHER_WORKSPACE = uuid.UUID("00000000-0000-0000-0000-0000000000f9")

# Deterministic identities (the tests dir is not an importable package, so
# these mirror conftest rather than importing it).
TEST_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
TEST_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
#: Raises the requests the suite's other callers decide: nobody decides their own.
PRODUCER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b3")


def make_test_principal(
    *,
    role: UserRole = UserRole.ADMIN,
    workspace_id: uuid.UUID = TEST_WORKSPACE_ID,
    user_id: uuid.UUID = TEST_USER_ID,
) -> Principal:
    return Principal(
        user_id=user_id,
        workspace_id=workspace_id,
        role=role,
        email="test-principal@scf.local",
        auth_method="test",
        scopes=["*"],
    )


@pytest.fixture
def grant_store() -> InMemoryGrantStore:
    return InMemoryGrantStore()


@pytest.fixture
def bus() -> InMemoryActivityBus:
    return InMemoryActivityBus()


@pytest.fixture
def service(grant_store: InMemoryGrantStore, bus: InMemoryActivityBus) -> ApprovalService:
    return ApprovalService(
        InMemoryApprovalRepository(),
        build_gate_registry(grant_store),
        ApprovalAuthorizer(),
        events=bus,
        redactor=redact_mapping,
    )


@pytest.fixture
def make_client(
    authenticate_app: Callable[..., FastAPI], service: ApprovalService
) -> Iterator[Callable[..., TestClient]]:
    """Factory building a client authenticated with a chosen role/workspace."""
    stack: list[TestClient] = []

    def _make(
        role: UserRole = UserRole.ADMIN,
        workspace_id: uuid.UUID = TEST_WORKSPACE_ID,
        user_id: uuid.UUID = TEST_USER_ID,
    ) -> TestClient:
        app = create_app()
        authenticate_app(
            app, make_test_principal(role=role, workspace_id=workspace_id, user_id=user_id)
        )
        app.dependency_overrides[get_approval_service] = lambda: service
        client = TestClient(app)
        client.__enter__()
        stack.append(client)
        return client

    yield _make
    for client in stack:
        client.__exit__(None, None, None)


@pytest.fixture
def producer(make_client: Callable[..., TestClient]) -> TestClient:
    """A member other than the deciders, raising the requests they decide."""
    return make_client(role=UserRole.MEMBER, user_id=PRODUCER_ID)


def _create(
    client: TestClient,
    gate_type: str = "pr",
    **over: object,
) -> dict:
    body: dict = {
        "gate_type": gate_type,
        # Not workflow_run: the engines alone open a run's spec/plan/pr gates.
        "subject_type": "changeset",
        "subject_id": str(uuid.uuid4()),
        "title": f"{gate_type} gate",
    }
    body.update(over)
    resp = client.post("/approvals", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_create_get_and_context(make_client: Callable[..., TestClient]) -> None:
    """AC#1/#3: create persists; context comes from the registered provider."""
    client = make_client()
    created = _create(
        client,
        "deploy",
        gate_payload={"environment": "production", "restricted_environment": True},
    )
    assert created["status"] == "pending"
    assert created["gate_type"] == "deploy"

    fetched = client.get(f"/approvals/{created['id']}")
    assert fetched.status_code == 200

    context = client.get(f"/approvals/{created['id']}/context")
    assert context.status_code == 200
    body = context.json()
    assert any(flag["category"] == "restricted_env" for flag in body["risk_flags"])
    assert "escalate" not in body["available_actions"]


def test_create_idempotent_while_pending(make_client: Callable[..., TestClient]) -> None:
    """AC#2: duplicate create returns the same pending gate."""
    client = make_client()
    subject_id = str(uuid.uuid4())
    first = _create(client, subject_id=subject_id)
    second = _create(client, subject_id=subject_id)
    assert second["id"] == first["id"]


def test_inbox_scoped_and_sorted(make_client: Callable[..., TestClient]) -> None:
    """AC#18: critical first; filters work; count matches the inbox."""
    client = make_client()
    _create(client, "pr", risk_level="info")
    _create(client, "policy_override", risk_level="critical")
    _create(client, "deploy", risk_level="warning")

    inbox = client.get("/approvals", params={"status": "pending"})
    assert inbox.status_code == 200
    assert [row["risk_level"] for row in inbox.json()] == ["critical", "warning", "info"]

    by_gate = client.get("/approvals", params={"gate_type": "deploy"})
    assert [row["gate_type"] for row in by_gate.json()] == ["deploy"]

    count = client.get("/approvals/count", params={"status": "pending"})
    assert count.json()["count"] == 3


def test_mine_filter_excludes_unresolvable(
    make_client: Callable[..., TestClient], producer: TestClient
) -> None:
    """AC#18: mine=true keeps only gates the actor may resolve."""
    _create(producer, "pr")
    _create(producer, "policy_override", risk_level="critical")

    member = make_client(role=UserRole.MEMBER)
    mine = member.get("/approvals", params={"mine": "true", "status": "pending"})
    assert {row["gate_type"] for row in mine.json()} == {"pr"}
    count = member.get("/approvals/count", params={"mine": "true"})
    assert count.json()["count"] == 1


def test_cross_workspace_404(make_client: Callable[..., TestClient]) -> None:
    """AC#16: another workspace's gate id looks nonexistent (never 403)."""
    owner = make_client()
    created = _create(owner)

    intruder = make_client(workspace_id=OTHER_WORKSPACE)
    for path in (
        f"/approvals/{created['id']}",
        f"/approvals/{created['id']}/context",
        f"/approvals/{created['id']}/decisions",
    ):
        assert intruder.get(path).status_code == 404
    denied = intruder.post(f"/approvals/{created['id']}/decision", json={"decision": "approve"})
    assert denied.status_code == 404

    inbox = intruder.get("/approvals")
    assert inbox.json() == []


def test_decision_authz_matrix(
    make_client: Callable[..., TestClient], producer: TestClient
) -> None:
    """AC#5/#6: viewer 403 (via the domain authorizer), agent-runner 403,
    member 403 on policy_override, admin 200."""
    admin = make_client(role=UserRole.ADMIN)
    override = _create(producer, "policy_override")
    pr = _create(producer, "pr")

    viewer = make_client(role=UserRole.VIEWER)
    resp = viewer.post(f"/approvals/{pr['id']}/decision", json={"decision": "approve"})
    assert resp.status_code == 403

    agent = make_client(role=UserRole.AGENT_RUNNER)
    resp = agent.post(f"/approvals/{pr['id']}/decision", json={"decision": "approve"})
    assert resp.status_code == 403

    member = make_client(role=UserRole.MEMBER)
    resp = member.post(f"/approvals/{override['id']}/decision", json={"decision": "approve"})
    assert resp.status_code == 403
    assert "admin" in resp.json()["detail"]

    resp = admin.post(f"/approvals/{pr['id']}/decision", json={"decision": "approve"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "approved"


def test_already_resolved_and_duplicate_vote_409(
    make_client: Callable[..., TestClient],
    producer: TestClient,
) -> None:
    client = make_client()
    created = _create(producer)
    first = client.post(f"/approvals/{created['id']}/decision", json={"decision": "approve"})
    assert first.status_code == 200
    second = client.post(f"/approvals/{created['id']}/decision", json={"decision": "reject"})
    assert second.status_code == 409


def test_a_decision_on_what_the_gate_no_longer_shows_is_refused(
    make_client: Callable[..., TestClient], producer: TestClient, service: ApprovalService
) -> None:
    client = make_client()
    gate = _create(producer, "deploy", gate_payload={"environment": "staging"})
    path = f"/approvals/{gate['id']}"
    seen = client.get(f"{path}/context").json()["revision"]
    assert seen and client.get(f"{path}/context").json()["revision"] == seen

    stored = service._repo._items[uuid.UUID(gate["id"])]  # type: ignore[attr-defined]
    stored.gate_payload = {"environment": "production", "restricted_environment": True}
    stale = client.post(f"{path}/decision", json={"decision": "approve", "revision": seen})
    assert stale.status_code == 409 and stale.json()["detail"].startswith("approval_changed")
    assert client.get(f"{path}/decisions").json() == []

    now = client.get(f"{path}/context").json()["revision"]
    assert now != seen
    decided = client.post(f"{path}/decision", json={"decision": "approve", "revision": now})
    assert decided.status_code == 200, decided.text
    assert [vote["counted"] for vote in client.get(f"{path}/decisions").json()] == [True]


def test_one_gate_says_why_the_caller_may_not_decide_it(
    make_client: Callable[..., TestClient], producer: TestClient
) -> None:
    path = f"/approvals/{_create(producer, 'policy_override')['id']}"
    admin, member = make_client(), make_client(role=UserRole.MEMBER)
    assert admin.get(path).json()["cannot_decide"] is None
    assert "admin" in member.get(path).json()["cannot_decide"]
    assert admin.post(f"{path}/decision", json={"decision": "reject"}).status_code == 200
    assert member.get(path).json()["cannot_decide"] is None  # nothing left to decide


def test_approve_blocked_returns_reasons(
    make_client: Callable[..., TestClient], producer: TestClient, service: ApprovalService
) -> None:
    """AC#11 (F08 approve-but-CI-red regression lock): status approved,
    completed False, blocking_reasons surfaced — no advance."""
    from scf_approval.models import (
        ApprovalDecisionRequest as _Dec,  # noqa: F401 (type reference)
    )
    from scf_approval.models import GateType, ResolutionOutcome

    class BlockedPrHook:
        gate_type = GateType.PR

        async def on_resolved(self, request, decision, actor, *, session=None):
            return ResolutionOutcome(
                completed=False,
                blocking_reasons=["CI status is failure (1 of 3 checks)"],
            )

    client = make_client()
    created = _create(producer)
    service._registry.register_hook(BlockedPrHook())
    resp = client.post(f"/approvals/{created['id']}/decision", json={"decision": "approve"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "approved"
    assert body["outcome"]["completed"] is False
    assert body["outcome"]["blocking_reasons"] == ["CI status is failure (1 of 3 checks)"]
    assert body["outcome"]["follow_up_state"] is None  # no review_approved emitted


def test_policy_override_approve_mints_consumable_grant(
    make_client: Callable[..., TestClient],
    producer: TestClient,
    grant_store: InMemoryGrantStore,
    agent_session: Session,
) -> None:
    """AC#14 end-to-end over HTTP: approve mints the single-use grant."""
    client = make_client(role=UserRole.ADMIN)
    # A gate names only its own workspace's run (PT-13, #337).
    agent_run_id = uuid.uuid4()
    agent_session.add(AgentRun(id=agent_run_id, workspace_id=TEST_WORKSPACE_ID, status="running"))
    agent_session.commit()
    for app in (client.app, producer.app):
        app.dependency_overrides[get_db] = lambda: agent_session  # type: ignore[attr-defined]
    call = {"tool": "shell", "action": "restricted_action"}
    fingerprint = action_fingerprint(call)
    created = _create(
        producer,
        "policy_override",
        subject_type="agent_run",
        subject_id=str(agent_run_id),
        agent_run_id=str(agent_run_id),
        risk_level="critical",
        gate_payload={
            "action": call,
            "blocked_by": ["restricted_actions"],
            "action_fingerprint": fingerprint,
        },
    )
    resp = client.post(f"/approvals/{created['id']}/decision", json={"decision": "approve"})
    assert resp.status_code == 200
    details = resp.json()["outcome"]["details"]
    assert details["signal"] == "policy_override.granted"
    assert details["single_use"] is True

    import asyncio

    async def consume_twice() -> tuple[bool, bool]:
        first = await grant_store.consume(agent_run_id=agent_run_id, action_fingerprint=fingerprint)
        second = await grant_store.consume(
            agent_run_id=agent_run_id, action_fingerprint=fingerprint
        )
        return first, second

    first, second = asyncio.run(consume_twice())
    assert first is True
    assert second is False


def test_escalate_keeps_pending_and_requires_admin(
    make_client: Callable[..., TestClient],
    producer: TestClient,
) -> None:
    """AC#13 over HTTP: escalate -> pending + critical; member then refused."""
    member = make_client(role=UserRole.MEMBER)
    admin = make_client(role=UserRole.ADMIN)
    created = _create(producer, "incident_remediation")

    resp = member.post(f"/approvals/{created['id']}/decision", json={"decision": "escalate"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"

    stored = admin.get(f"/approvals/{created['id']}").json()
    assert stored["risk_level"] == "critical"

    # NOTE: member and admin share TEST_USER_ID in this suite, so the admin
    # retry below also exercises the duplicate-vote guard when ids collide;
    # use the authz refusal assertion on the member only.
    refused = member.post(f"/approvals/{created['id']}/decision", json={"decision": "approve"})
    assert refused.status_code == 403


def test_decision_body_cannot_forge_decider(
    make_client: Callable[..., TestClient], producer: TestClient
) -> None:
    """The resolver identity comes from the authenticated principal only."""
    client = make_client()
    created = _create(producer)
    resp = client.post(
        f"/approvals/{created['id']}/decision",
        json={"decision": "approve", "resolver_user_id": str(uuid.uuid4())},
    )
    assert resp.status_code == 200
    stored = client.get(f"/approvals/{created['id']}").json()
    assert stored["resolver_user_id"] == str(TEST_USER_ID)


def test_gate_payload_secret_redaction(make_client: Callable[..., TestClient]) -> None:
    """AC#17: secret-shaped values never survive into the stored gate."""
    client = make_client()
    created = _create(
        client,
        gate_payload={"api_key": "sk-supersecret1234567890", "note": "plain"},
    )
    assert created["gate_payload"]["api_key"] == "[REDACTED]"
    assert created["gate_payload"]["note"] == "plain"


def test_expired_gates_swept(
    make_client: Callable[..., TestClient], service: ApprovalService
) -> None:
    """SLA sweep marks overdue pending gates expired (surfaced via the API)."""
    import asyncio

    client = make_client()
    created = _create(client, expires_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat())
    asyncio.run(service.expire_pending())
    stored = client.get(f"/approvals/{created['id']}").json()
    assert stored["status"] == "expired"


def test_callers_cannot_open_workflow_run_gates(make_client: Callable[..., TestClient]) -> None:
    """Only the workflow engines open them: their payload feeds the merge guard."""
    client = make_client()
    resp = client.post(
        "/approvals",
        json={
            "gate_type": "pr",
            "subject_type": "workflow_run",
            "subject_id": str(uuid.uuid4()),
            "workflow_run_id": str(uuid.uuid4()),
            "title": "forged merge gate",
            "gate_payload": {"ci_status_green": True, "spec_validated": True},
        },
    )
    assert resp.status_code == 422
    assert "workflow engine" in resp.text


# --- a requester's own request ------------------------------------------------ #


def test_the_caller_is_the_requester_and_cannot_decide_it(
    make_client: Callable[..., TestClient],
) -> None:
    """A body cannot claim another requester; the one who raised it is refused, saying why."""
    client = make_client(role=UserRole.ADMIN)
    created = _create(client, requested_actor="system")
    assert created["requested_actor"] == f"user:{TEST_USER_ID}"

    resp = client.post(f"/approvals/{created['id']}/decision", json={"decision": "approve"})
    assert resp.status_code == 403
    assert "you raised this approval request" in resp.json()["detail"]

    other = make_client(role=UserRole.MEMBER, user_id=PRODUCER_ID)
    resp = other.post(f"/approvals/{created['id']}/decision", json={"decision": "approve"})
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("gate_names", ["workflow run", "agent run", "subject", "revision"])
def test_the_runner_that_made_a_change_leaves_its_pr_gate_to_another_person(
    gate_names: str,
    authenticate_app: Callable[..., FastAPI],
    agent_session: Session,
    grant_store: InMemoryGrantStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refused and shown beforehand for whoever's runner made a commit in any attempt; a
    lease that brought none, a run of another workflow and other people are unaffected."""
    monkeypatch.setattr(
        scf_api.db, "get_session_factory", lambda: sessionmaker(bind=agent_session.get_bind())
    )
    s = agent_session
    first, second, idle, elsewhere, other = people = [uuid.uuid4() for _ in range(5)]
    s.add_all(
        User(id=p, workspace_id=TEST_WORKSPACE_ID, email=f"{p}@a.test", role="member")
        for p in people
    )
    project = Project(workspace_id=TEST_WORKSPACE_ID, name="Core", key="C")
    s.add(project)
    s.flush()
    tasks = [
        Task(workspace_id=TEST_WORKSPACE_ID, project_id=project.id, key=f"C-{n}", title="t")
        for n in range(2)
    ]
    s.add_all(tasks)
    s.flush()
    workflows = [WorkflowRun(workspace_id=TEST_WORKSPACE_ID, task_id=t.id) for t in tasks]
    s.add_all(workflows)
    s.flush()

    def leased(
        owner: uuid.UUID,
        workflow: WorkflowRun | None,
        artifacts: dict[str, str],
        at: str = "b" * 40,
    ) -> uuid.UUID:
        runner = ExternalRunner(workspace_id=TEST_WORKSPACE_ID, owner_user_id=owner, name="r")
        run = AgentRun(
            workspace_id=TEST_WORKSPACE_ID,
            workflow_run_id=workflow.id if workflow else None,
            role="implementer",
            output={"artifacts": artifacts},
        )
        s.add_all([runner, run])
        s.flush()
        s.add(
            ExternalRun(
                agent_run_id=run.id,
                workspace_id=TEST_WORKSPACE_ID,
                started_by=owner,
                runner_id=runner.id,
                repo="acme/app",
                base_commit=at,
                branch="scf/run",
            )
        )
        s.flush()
        return run.id

    made = {"base_commit": "b" * 40, "head_commit": "c" * 40}
    first_run = leased(first, workflows[0], made)
    # Both are revisions, leased at the first run's head: only one of them commits.
    second_run = leased(second, workflows[0], {**made, "head_commit": "d" * 40}, "c" * 40)
    leased(idle, workflows[0], made, "c" * 40)
    leased(idle, workflows[0], {})
    leased(idle, workflows[0], {**made, "head_commit": made["base_commit"]})
    leased(elsewhere, workflows[1], made)
    leased(elsewhere, None, made)
    s.commit()

    service = ApprovalService(
        InMemoryApprovalRepository(),
        build_gate_registry(grant_store),
        ApprovalAuthorizer(requester_may_decide=lambda _ws: True, runner_owners=runner_owners),
    )
    names: dict[str, dict[str, uuid.UUID]] = {
        "workflow run": {"subject_id": uuid.uuid4(), "workflow_run_id": workflows[0].id},
        "agent run": {"subject_id": uuid.uuid4(), "agent_run_id": first_run},
        "subject": {"subject_id": first_run},
        "revision": {"subject_id": uuid.uuid4(), "agent_run_id": second_run},
    }
    gate = asyncio.run(
        service.create(
            workspace_id=TEST_WORKSPACE_ID,
            gate_type=GateType.PR,
            subject_type="agent_run" if gate_names == "subject" else "changeset",
            **names[gate_names],
        )
    )

    def client_of(user_id: uuid.UUID) -> TestClient:
        app = authenticate_app(
            create_app(), make_test_principal(role=UserRole.MEMBER, user_id=user_id)
        )
        app.dependency_overrides[get_approval_service] = lambda: service
        app.dependency_overrides[get_db] = lambda: agent_session
        return TestClient(app)

    for owner in (first, second):
        client = client_of(owner)
        [row] = client.get("/approvals", params={"status": "pending"}).json()
        assert "your runner made this change" in row["cannot_decide"]
        assert client.get("/approvals", params={"mine": True}).json() == []
        for decision in ("approve", "reject", "request_changes", "escalate"):
            resp = client.post(
                f"/approvals/{gate.id}/decision", json={"decision": decision, "note": "x"}
            )
            assert resp.status_code == 403, decision
            assert resp.json()["detail"] == row["cannot_decide"]

    for person in (idle, elsewhere, other):
        [row] = client_of(person).get("/approvals", params={"mine": True}).json()
        assert row["cannot_decide"] is None


@pytest.mark.parametrize("backend", ["db", "memory"])
def test_the_api_asks_who_made_a_change_where_approvals_are_stored(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "approval_backend", backend)
    get_approval_service.cache_clear()
    try:
        authorizer = get_approval_service()._authorizer
    finally:
        get_approval_service.cache_clear()
    assert authorizer._runner_owners is (runner_owners if backend == "db" else None)


def test_a_workspace_setting_lets_requesters_decide_their_own_requests(
    authenticate_app: Callable[..., FastAPI],
    agent_session: Session,
    grant_store: InMemoryGrantStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off by default, admin-only and audited; on, the requester decides their own request."""
    monkeypatch.setattr(
        scf_api.db, "get_session_factory", lambda: sessionmaker(bind=agent_session.get_bind())
    )
    service = ApprovalService(
        InMemoryApprovalRepository(),
        build_gate_registry(grant_store),
        ApprovalAuthorizer(requester_may_decide=requester_may_decide),
    )

    def client_as(role: UserRole) -> TestClient:
        app = create_app()
        authenticate_app(app, make_test_principal(role=role))
        app.dependency_overrides[get_approval_service] = lambda: service
        app.dependency_overrides[get_db] = lambda: agent_session
        return TestClient(app)

    admin, member = client_as(UserRole.ADMIN), client_as(UserRole.MEMBER)
    assert member.get("/approvals/settings").json() == {"requester_may_decide": False}
    first = _create(member)
    refused = member.post(f"/approvals/{first['id']}/decision", json={"decision": "approve"})
    assert refused.status_code == 403

    on = {"requester_may_decide": True}
    assert member.put("/approvals/settings", json=on).status_code == 403
    assert admin.put("/approvals/settings", json={"bogus": True}).status_code == 422
    resp = admin.put("/approvals/settings", json=on)
    assert resp.status_code == 200, resp.text
    assert member.get("/approvals/settings").json() == on

    resp = member.post(f"/approvals/{first['id']}/decision", json={"decision": "approve"})
    assert resp.status_code == 200, resp.text
    agent_session.expire_all()
    workspace = agent_session.get(Workspace, TEST_WORKSPACE_ID)
    assert workspace is not None and workspace.settings["approvals"] == on
    (row,) = agent_session.scalars(
        select(AuditLog).where(AuditLog.action == "approvals.settings_updated")
    ).all()
    assert row.details == on


def test_the_agent_run_filter_reaches_the_service(
    make_client: Callable[..., TestClient], service: ApprovalService
) -> None:
    run = uuid.uuid4()

    async def open_gate(workspace_id: uuid.UUID, agent_run_id: uuid.UUID | None) -> str:
        gate = await service.create(
            workspace_id=workspace_id,
            gate_type=GateType.PR,
            subject_type="changeset",
            subject_id=uuid.uuid4(),
            agent_run_id=agent_run_id,
        )
        return str(gate.id)

    of_run = asyncio.run(open_gate(TEST_WORKSPACE_ID, run))
    asyncio.run(open_gate(TEST_WORKSPACE_ID, None))
    asyncio.run(open_gate(OTHER_WORKSPACE, run))
    listed = make_client().get("/approvals", params={"agent_run_id": str(run)})
    assert [row["id"] for row in listed.json()] == [of_run]
    assert make_client().get("/approvals", params={"agent_run_id": "x"}).status_code == 422
