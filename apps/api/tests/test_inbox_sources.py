"""Deploy gates, spec questions, incidents and budgets in the inbox, and urgency (#617)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scf_api.deps import Principal
from scf_api.main import create_app
from scf_api.observability.redaction import redact_mapping
from scf_api.routers.observability import get_observability_analytics_service
from scf_api.routers.spec import SpecEngineRegistry, get_spec_registry
from scf_api.services.approval_service import build_gate_registry, get_approval_service
from scf_api.services.observability_analytics_service import build_analytics_service
from scf_approval import (
    ApprovalAuthorizer,
    ApprovalService,
    InMemoryActivityBus,
    InMemoryApprovalRepository,
)
from scf_approval.providers import InMemoryGrantStore
from scf_contracts import OpenQuestion, SpecManifest, SpecStatus, UserRole
from scf_db.models import AgentRun, CostEvent, CostEventKind, Page, Task
from scf_db.models.deployment import (
    Deployment,
    DeploymentApproval,
    Environment,
    EnvironmentPipeline,
)
from scf_db.models.enums import DeploymentState, IncidentState, RunStatus
from scf_db.models.obs_analytics import Budget
from scf_db.models.planning import Incident

WS = uuid.UUID("00000000-0000-0000-0000-0000000617a1")
WS2 = uuid.UUID("00000000-0000-0000-0000-0000000617a2")
ME = uuid.UUID("00000000-0000-0000-0000-0000000617b1")
OTHER = uuid.UUID("00000000-0000-0000-0000-0000000617b2")
T0 = datetime(2026, 12, 1, 9, tzinfo=UTC)


class World:
    """The app, its stores, and clients for any caller."""

    def __init__(self, db: Any, authenticate: Callable[..., FastAPI], root: Path) -> None:
        self.db = db
        self.authenticate = authenticate
        self.specs = SpecEngineRegistry(root)
        self.approvals = ApprovalService(
            InMemoryApprovalRepository(),
            build_gate_registry(InMemoryGrantStore()),
            ApprovalAuthorizer(),
            events=InMemoryActivityBus(),
            redactor=redact_mapping,
        )
        self.clients: list[TestClient] = []
        db.seed_task(WS)
        db.seed_task(WS2)

    def client(
        self,
        role: UserRole = UserRole.ADMIN,
        user_id: uuid.UUID = ME,
        workspace_id: uuid.UUID = WS,
    ) -> TestClient:
        app = self.db.install(create_app())
        self.authenticate(
            app,
            Principal(
                user_id=user_id,
                workspace_id=workspace_id,
                role=role,
                auth_method="test",
                scopes=["*"],
                decides=True,
            ),
        )
        app.dependency_overrides[get_approval_service] = lambda: self.approvals
        app.dependency_overrides[get_spec_registry] = lambda: self.specs
        app.dependency_overrides[get_observability_analytics_service] = lambda: (
            build_analytics_service(self.db.factory)
        )
        client = TestClient(app)
        client.__enter__()
        self.clients.append(client)
        return client

    def add(self, *rows: Any) -> None:
        with self.db.factory() as s:
            s.add_all(rows)
            s.commit()

    def project(self, workspace_id: uuid.UUID = WS) -> uuid.UUID:
        with self.db.factory() as s:
            task = s.query(Task).filter(Task.workspace_id == workspace_id).first()
            found: uuid.UUID = task.project_id
            return found

    def deployment(
        self,
        *,
        workspace_id: uuid.UUID = WS,
        initiated_by: str = f"user:{OTHER}",
        approvers: list[uuid.UUID] | None = None,
        state: DeploymentState = DeploymentState.AWAITING_APPROVAL,
        at: datetime = T0,
    ) -> uuid.UUID:
        project_id = self.project(workspace_id)
        with self.db.factory() as s:
            pipeline = EnvironmentPipeline(
                workspace_id=workspace_id, project_id=project_id, repo_id=uuid.uuid4().hex
            )
            s.add(pipeline)
            s.flush()
            env = Environment(
                workspace_id=workspace_id,
                pipeline_id=pipeline.id,
                name="production",
                rank=0,
                gate_config={
                    "min_approvals": 2,
                    "approver_user_ids": [str(a) for a in approvers or []],
                },
            )
            s.add(env)
            s.flush()
            deployment = Deployment(
                workspace_id=workspace_id,
                project_id=project_id,
                pipeline_id=pipeline.id,
                environment_id=env.id,
                environment_name="production",
                repo_id="acme/app",
                commit_sha="a" * 40,
                initiated_by=initiated_by,
                state=state,
                requested_at=at,
            )
            s.add(deployment)
            s.commit()
            return deployment.id

    def spec(self, key: str, status: SpecStatus, *questions: OpenQuestion) -> None:
        self.specs.for_workspace(WS).write_manifest(
            SpecManifest(id=key, name="Export", status=status, open_questions=list(questions))
        )

    def budget(self, *, hard_cap: bool, spent: str, workspace_id: uuid.UUID = WS) -> uuid.UUID:
        budget = Budget(
            workspace_id=workspace_id, name="month", amount=Decimal("10.00"), hard_cap=hard_cap
        )
        with self.db.factory() as s:
            s.add(budget)
            s.add(
                CostEvent(
                    workspace_id=workspace_id,
                    kind=CostEventKind.COMPLETION,
                    provider="anthropic",
                    model="m",
                    cost_usd=Decimal(spent),
                    request_id=uuid.uuid4().hex,
                    occurred_at=datetime.now(UTC) - timedelta(hours=1),
                )
            )
            s.commit()
            return budget.id


@pytest.fixture
def world(
    workflow_db: Any, authenticate_app: Callable[..., FastAPI], tmp_path: Path
) -> Iterator[World]:
    made = World(workflow_db, authenticate_app, tmp_path)
    yield made
    for client in made.clients:
        client.__exit__(None, None, None)


def _items(client: TestClient) -> list[dict[str, Any]]:
    resp = client.get("/inbox")
    assert resp.status_code == 200, resp.text
    items: list[dict[str, Any]] = resp.json()["items"]
    count = client.get("/inbox/count").json()
    assert count == {"count": len(items)}  # the badge is always the list's length
    return items


def _set(world: World, model: Any, row_id: uuid.UUID, **values: Any) -> None:
    with world.db.factory() as s:
        row = s.get(model, row_id)
        for name, value in values.items():
            setattr(row, name, value)
        s.commit()


Q = OpenQuestion(id="Q1", text="Which format?")


def test_a_deploy_gate_is_listed_until_it_is_decided(world: World) -> None:
    client = world.client()
    deployment = world.deployment()
    world.deployment(state=DeploymentState.DEPLOYING)
    world.deployment(workspace_id=WS2)

    [item] = _items(client)
    assert (item["id"], item["kind"]) == (f"deploy:{deployment}", "deploy_gate")
    assert (item["urgency"], item["link"]) == ("blocking", "/deployments")
    assert item["title"] == "Deploy acme/app to production"
    assert "production" in item["reason"]
    assert datetime.fromisoformat(item["waiting_since"]) == T0

    _set(world, Deployment, deployment, state=DeploymentState.GATE_REJECTED)
    assert _items(client) == []


def test_a_deploy_gate_is_shown_only_to_who_may_decide_it(world: World) -> None:
    world.deployment(initiated_by=f"user:{ME}")  # nobody approves their own
    world.deployment(approvers=[OTHER])
    voted = world.deployment()
    world.add(
        DeploymentApproval(
            workspace_id=WS, deployment_id=voted, approver_user_id=ME, decision="approve"
        )
    )

    assert _items(world.client()) == []
    theirs = _items(world.client(user_id=OTHER, role=UserRole.MEMBER))
    assert [i["kind"] for i in theirs] == ["deploy_gate"]
    assert _items(world.client(user_id=OTHER, role=UserRole.VIEWER)) == []


def test_a_spec_waits_until_its_questions_are_answered(world: World) -> None:
    client = world.client()
    world.spec("SPEC-1", SpecStatus.CLARIFYING, Q, OpenQuestion(id="Q2", text="When?"))
    world.spec("SPEC-2", SpecStatus.DRAFT, Q)
    world.spec("SPEC-3", SpecStatus.DRAFT, OpenQuestion(id="Q1", text="?", resolution="Yes"))
    world.spec("SPEC-4", SpecStatus.APPROVED, Q)

    items = _items(client)
    assert [(i["title"], i["reason"], i["urgency"]) for i in items] == [
        ("SPEC-1: Export", "2 open questions", "blocking"),
        ("SPEC-2: Export", "1 open question", "normal"),
    ]
    assert {i["kind"] for i in items} == {"spec_question"}
    assert _items(world.client(role=UserRole.VIEWER)) == []
    assert _items(world.client(workspace_id=WS2)) == []

    answered = OpenQuestion(id="Q1", text="Which format?", resolution="CSV")
    world.spec("SPEC-2", SpecStatus.DRAFT, answered)
    assert [i["id"] for i in _items(client)] == ["spec:SPEC-1:2"]


def test_an_unreadable_spec_does_not_take_the_inbox_down(world: World) -> None:
    client = world.client()
    world.spec("SPEC-1", SpecStatus.DRAFT, Q)
    [manifest] = world.specs.for_workspace(WS).root.glob("*/manifest.yaml")
    manifest.write_text("{", encoding="utf-8")
    world.spec("SPEC-2", SpecStatus.DRAFT, Q)
    world.deployment()

    assert {i["id"].split(":")[0] for i in _items(client)} == {"deploy", "spec"}


def test_open_incidents_are_listed(world: World) -> None:
    client = world.client()
    record = Incident(
        workspace_id=WS,
        project_id=world.project(),
        key="INC-1",
        title="Errors up",
        lifecycle_state="incident_created",
    )
    board = Incident(workspace_id=WS, project_id=world.project(), key="INC-7", title="Slow")
    world.add(
        board,
        record,
        Incident(
            workspace_id=WS,
            project_id=world.project(),
            key="INC-8",
            title="Done",
            state=IncidentState.RESOLVED,
        ),
        Incident(workspace_id=WS2, project_id=world.project(WS2), key="INC-9", title="Theirs"),
    )

    items = {i["title"]: i for i in _items(client)}
    assert set(items) == {"INC-1: Errors up", "INC-7: Slow"}
    declared = items["INC-1: Errors up"]
    assert (declared["kind"], declared["urgency"]) == ("incident", "normal")
    assert declared["reason"] == "medium incident, incident_created"
    assert _items(world.client(role=UserRole.VIEWER)) == []

    # Waiting on a decision is a new wait, and a blocking one.
    mark = client.put(f"/inbox/items/{declared['id']}/state", json={"state": "dismissed"})
    assert mark.status_code == 204, mark.text
    _set(world, Incident, record.id, lifecycle_state="awaiting_approval")
    waiting = {i["title"]: i for i in _items(client)}["INC-1: Errors up"]
    assert waiting["urgency"] == "blocking"

    _set(world, Incident, record.id, lifecycle_state="cancelled")
    _set(world, Incident, board.id, state=IncidentState.RESOLVED)
    assert _items(client) == []


@pytest.mark.parametrize(
    ("hard_cap", "urgency", "reason"),
    [(True, "blocking", "spend_cap_reached"), (False, "normal", "over_budget")],
)
def test_a_budget_over_its_cap_is_an_admins(
    world: World, hard_cap: bool, urgency: str, reason: str
) -> None:
    client = world.client()
    budget = world.budget(hard_cap=hard_cap, spent="12.50")
    world.budget(hard_cap=True, spent="99", workspace_id=WS2)

    [item] = _items(client)
    assert item["id"].startswith(f"budget:{budget}:")
    assert (item["kind"], item["urgency"]) == ("budget_over_cap", urgency)
    assert item["reason"].startswith(reason) and "12.50 of 10.00 USD" in item["reason"]
    assert _items(world.client(role=UserRole.MEMBER)) == []

    _set(world, Budget, budget, amount=Decimal("50.00"))
    assert _items(client) == []


def test_a_budget_under_its_cap_is_not_listed(world: World) -> None:
    world.budget(hard_cap=True, spent="9.99")
    assert _items(world.client()) == []


def test_a_budget_that_cannot_be_evaluated_is_listed(world: World) -> None:
    budget = world.budget(hard_cap=False, spent="1")
    _set(world, Budget, budget, currency="EUR")

    [item] = _items(world.client())
    assert item["reason"].startswith("spend_unknown")


def test_blocking_items_come_first_then_the_oldest(world: World) -> None:
    client = world.client()
    with world.db.factory() as s:
        task = s.query(Task).filter(Task.workspace_id == WS).first()
        # A failed run is the oldest, and nothing waits on it.
        failed = AgentRun(
            workspace_id=WS,
            task_id=task.id,
            status=RunStatus.FAILED,
            completed_at=T0 - timedelta(days=9),
        )
        s.add(failed)
        s.commit()
    newer = world.deployment(at=T0)
    older = world.deployment(at=T0 - timedelta(days=1))
    expected = [f"deploy:{older}", f"deploy:{newer}", f"agent_run:{failed.id}"]

    assert [i["id"] for i in _items(client)] == expected
    seen: list[str] = []
    cursor = None
    while True:
        page = client.get("/inbox", params={"limit": 1, **({"cursor": cursor} if cursor else {})})
        seen += [i["id"] for i in page.json()["items"]]
        cursor = page.json()["next_cursor"]
        if cursor is None:
            break
    assert seen == expected
    for bad in ("x", f"soon|{T0.isoformat()}|a", "normal|never|a"):
        assert client.get("/inbox", params={"cursor": bad}).status_code == 422


def test_runs_wait_only_on_a_caller_who_can_move_them(world: World) -> None:
    with world.db.factory() as s:
        task = s.query(Task).filter(Task.workspace_id == WS).first()
        s.add(AgentRun(workspace_id=WS, task_id=task.id, status=RunStatus.FAILED))
        s.commit()

    assert len(_items(world.client(role=UserRole.MEMBER))) == 1
    assert _items(world.client(role=UserRole.VIEWER)) == []


def test_each_source_names_its_typed_reason_and_a_page_waits_a_week(world: World) -> None:
    """#625: what the inbox groups by; a run's own page is not listed beside the run."""
    client = world.client()
    world.deployment()
    world.spec("SPEC-1", SpecStatus.DRAFT, Q)
    world.add(
        Incident(workspace_id=WS, project_id=world.project(), key="INC-1", title="Errors up"),
        _page("deployment:1"),
        _page("run:1:2"),
        _page("deployment:2", created_at=datetime.now(UTC) - timedelta(days=8)),
        _page("deployment:3", workspace_id=WS2),
    )
    world.budget(hard_cap=False, spent="12.50")

    items = _items(client)
    assert {(i["kind"], i["exception"]) for i in items} == {
        ("deploy_gate", "deploy_approval"),
        ("spec_question", "spec_question"),
        ("incident", "incident"),
        ("budget_over_cap", "spend_cap"),
        ("page", "canary_restore_failed"),
    }
    [page] = [i for i in items if i["kind"] == "page"]
    assert (page["title"], page["link"]) == ("Canary restore failed", "/deployments")

    mark = client.put(f"/inbox/items/{page['id']}/state", json={"state": "done"})
    assert mark.status_code == 204, mark.text
    assert "page" not in {i["kind"] for i in _items(client)}
    assert _items(world.client(role=UserRole.VIEWER)) == []


def _page(key: str, workspace_id: uuid.UUID = WS, **values: Any) -> Page:
    return Page(
        workspace_id=workspace_id,
        reason="canary_restore_failed",
        key=key,
        link="/deployments",
        **values,
    )
