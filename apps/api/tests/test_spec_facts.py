"""The facts behind a spec approval: recorded once, retried, compared and told (#775).

Over HTTP, on SQLite and on Postgres: ``POST /spec/specs/{id}/approve`` with and without a
screen, and a run's ``spec`` gate. The policy's answer is in the worker's tests.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, select, update
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers.observability import get_observability_analytics_service
from scf_api.routers.spec import SpecEngineRegistry, get_spec_registry
from scf_api.services import spec_facts
from scf_api.services.approval_service import build_gate_registry, get_approval_service
from scf_api.services.observability_analytics_service import build_analytics_service
from scf_api.services.spec_facts import changed_since_approval, settle
from scf_api.services.workflow_engine import select_workflow_engine
from scf_api.services.world_service import make_world_service
from scf_api.settings import get_settings
from scf_approval import ApprovalAuthorizer, ApprovalService, InMemoryApprovalRepository
from scf_approval.providers import InMemoryGrantStore
from scf_contracts import UserRole
from scf_db.models import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStatus,
    AuditLog,
    Project,
    RepositoryConnection,
    Task,
    User,
    Workspace,
    WorldDecision,
    WorldDecisionDue,
)
from scf_db.models.enums import ApprovalGate
from scf_db.models.world import REMOVAL_BLANKS, WorldRemoval
from scf_spec import FileSpecEngine, spec_id_for_key
from scf_world import RelationKind, SourceKind, StatementInput
from scf_world.removal import plan_removal, remove_fact

WS, RIVAL = uuid.UUID(int=0x7751), uuid.UUID(int=0x7752)
AUTHOR, APPROVER, BYSTANDER = (uuid.UUID(int=0x77500 + n) for n in range(3))
TO_SPEC = ("generate_spec_draft", "gather_clarifications", "submit_spec_for_review")


class App:
    """One database and one spec store, with a client for each member."""

    def __init__(self, engine: Engine, root: Path) -> None:
        self.root = root
        self.factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
        self.registry = SpecEngineRegistry(root)
        self.approvals = ApprovalService(
            InMemoryApprovalRepository(),
            build_gate_registry(InMemoryGrantStore(), engine_factory=self._engine_for),
            ApprovalAuthorizer(),
        )
        with self.factory() as s:
            s.add_all(
                [Workspace(id=WS, name="A", slug="a"), Workspace(id=RIVAL, name="B", slug="b")]
            )
            s.flush()
            s.add_all(
                User(id=u, workspace_id=WS, email=f"{u.int}@acme.test")
                for u in (AUTHOR, APPROVER, BYSTANDER)
            )
            s.add(RepositoryConnection(workspace_id=WS, repo_id="acme/api", name="acme/api"))
            s.commit()

    @contextmanager
    def _engine_for(self, workspace_id: uuid.UUID) -> Iterator[object]:
        with self.factory() as session:
            yield select_workflow_engine(session=session, workspace_id=workspace_id)
            session.commit()

    def app(self, user: uuid.UUID, workspace: uuid.UUID, role: UserRole) -> FastAPI:
        app = create_app()

        def _get_db() -> Iterator[Session]:
            with self.factory() as session:
                yield session

        app.dependency_overrides[get_db] = _get_db
        app.dependency_overrides[get_spec_registry] = lambda: self.registry
        app.dependency_overrides[get_approval_service] = lambda: self.approvals
        app.dependency_overrides[get_observability_analytics_service] = lambda: (
            build_analytics_service(self.factory)
        )
        app.dependency_overrides[get_current_principal] = lambda: Principal(
            user_id=user,
            workspace_id=workspace,
            role=role,
            email="m@acme.test",
            auth_method="test",
            scopes=["*"],
        )
        return app

    def client(
        self,
        user: uuid.UUID = APPROVER,
        workspace: uuid.UUID = WS,
        role: UserRole = UserRole.MEMBER,
    ) -> TestClient:
        return TestClient(self.app(user, workspace, role))

    def spec(self, name: str = "Search in Atlas") -> str:
        """A spec by the author, ready to approve; its key."""
        author = self.client(AUTHOR)
        epic = author.post("/board/epics", json={"title": "Search"}).json()["id"]
        manifest = author.post(
            "/spec/specs",
            json={
                "epic_id": epic,
                "name": name,
                "requirements": [{"id": "R1", "text": "Customers are found by name"}],
            },
        ).json()
        manifest["repos"] = ["acme/api"]
        manifest["acceptance_criteria"] = [{"id": "A1", "req_refs": ["R1"], "text": "Found."}]
        saved = author.put(f"/spec/specs/{manifest['id']}", json=manifest)
        assert saved.status_code == 200, saved.text
        return str(manifest["id"])

    def fact(self, value: str = "Postgres 16", *, subject: str = "Atlas", **said: Any) -> uuid.UUID:
        with self.factory() as s:
            fact = make_world_service(s).assert_input(
                WS,
                StatementInput(phrase="runs on", subject_name=subject, value=value, **said),
                source_kind=SourceKind.PERSON,
                actor="u1",
            )
            s.commit()
            return fact.fact.id

    def replace(self, fact_id: uuid.UUID, value: str, **said: Any) -> uuid.UUID:
        with self.factory() as s:
            fact = make_world_service(s).supersede(
                WS,
                fact_id,
                StatementInput(phrase="runs on", subject_name="Atlas", value=value, **said),
                source_kind=SourceKind.PERSON,
                actor="u1",
            )
            s.commit()
            return fact.fact.id

    def decisions(self) -> list[WorldDecision]:
        with self.factory() as s:
            return list(s.scalars(select(WorldDecision)))

    def due(self) -> list[WorldDecisionDue]:
        with self.factory() as s:
            return list(s.scalars(select(WorldDecisionDue)))

    def inbox(
        self,
        user: uuid.UUID,
        role: UserRole = UserRole.MEMBER,
        kind: str = "spec_fact_changed",
    ) -> list[dict[str, Any]]:
        resp = self.client(user, role=role).get("/inbox")
        assert resp.status_code == 200, resp.text
        return [i for i in resp.json()["items"] if i["kind"] == kind]


@pytest.fixture
def world(db_engine: Engine, tmp_path: Path) -> App:
    return App(db_engine, tmp_path / "specs")


def _facts(world: App, key: str) -> dict[str, Any]:
    resp = world.client().get(f"/spec/specs/{key}/facts")
    assert resp.status_code == 200, resp.text
    return resp.json()


# --- each way to approve --------------------------------------------------- #


def test_an_approval_over_the_api_records_what_would_have_been_shown(world: App) -> None:
    fact, _other = world.fact(), world.fact(subject="Borealis")
    key = world.spec()

    assert world.client().post(f"/spec/specs/{key}/approve").status_code == 200

    [decision] = world.decisions()
    assert decision.key == f"spec:{spec_id_for_key(key)}:v2"
    assert decision.fact_ids == [str(fact)]
    assert decision.actor == str(APPROVER)
    assert decision.links == {
        "spec": key,
        "spec_id": str(spec_id_for_key(key)),
        "version": 2,
        "shown": False,
        "approvals": [
            {
                "actor": str(APPROVER),
                "at": decision.links["approvals"][0]["at"],
                "shown": False,
                "fact_ids": [str(fact)],
            }
        ],
    }
    assert world.due() == []
    with world.factory() as s:
        [entry] = s.scalars(select(AuditLog).where(AuditLog.action == "world.decision_recorded"))
        assert (entry.actor_id, entry.details["fact_count"]) == (APPROVER, 1)


def test_an_approval_on_the_web_records_what_was_on_the_screen(world: App) -> None:
    world.fact()
    key = world.spec()
    shown = _facts(world, key)
    assert (shown["recorded"], shown["waiting"]) == (False, False)
    assert [f["text"] for f in shown["facts"]] == ["Atlas runs on Postgres 16"]
    world.fact("Redis 8")  # recorded after the page was opened: nobody saw it

    ids = [f["id"] for f in shown["facts"]]
    resp = world.client().post(f"/spec/specs/{key}/approve", json={"fact_ids": ids})

    assert resp.status_code == 200, resp.text
    [decision] = world.decisions()
    assert (decision.fact_ids, decision.links["shown"]) == (ids, True)
    after = _facts(world, key)
    assert (after["recorded"], after["shown"], [f["id"] for f in after["facts"]]) == (
        True,
        True,
        ids,
    )


def _run_at_its_spec_gate(world: App, key: str) -> tuple[uuid.UUID, uuid.UUID]:
    with world.factory() as s:
        project = Project(workspace_id=WS, name="P", key="P")
        s.add(project)
        s.flush()
        task = Task(
            workspace_id=WS,
            project_id=project.id,
            title="Search",
            key="P-1",
            spec_id=spec_id_for_key(key),
        )
        s.add(task)
        s.commit()
        task_id = task.id
    client = world.client(AUTHOR)
    run_id = client.post("/workflow/runs", json={"task_id": str(task_id)}).json()["id"]
    for name in TO_SPEC:
        resp = client.post(f"/workflow/runs/{run_id}/transition", json={"event": name})
        assert resp.status_code == 200, resp.text
    [gate] = client.get("/approvals", params={"status": "pending"}).json()
    return uuid.UUID(run_id), uuid.UUID(gate["id"])


@pytest.mark.parametrize("on_screen", [True, False])
def test_a_runs_spec_gate_records_the_facts_it_showed(world: App, on_screen: bool) -> None:
    fact = world.fact()
    key = world.spec()
    _, gate = _run_at_its_spec_gate(world, key)
    context = world.client().get(f"/approvals/{gate}/context").json()
    assert context["knowledge_refs"] == [
        {"fact_id": str(fact), "title": "Atlas runs on Postgres 16", "path": None}
    ]

    body: dict[str, Any] = {"decision": "approve"}
    if on_screen:
        body["fact_ids"] = [ref["fact_id"] for ref in context["knowledge_refs"]]
    resp = world.client().post(f"/approvals/{gate}/decision", json=body)

    assert resp.status_code == 200, resp.text
    [decision] = world.decisions()
    assert decision.fact_ids == [str(fact)]
    assert decision.links["shown"] is on_screen
    assert world.due() == []


def test_a_gate_that_is_rejected_records_nothing(world: App) -> None:
    world.fact()
    _, gate = _run_at_its_spec_gate(world, world.spec())
    resp = world.client().post(
        f"/approvals/{gate}/decision", json={"decision": "reject", "note": "no"}
    )
    assert resp.status_code == 200, resp.text
    assert (world.decisions(), world.due()) == ([], [])


def test_an_approval_that_is_refused_records_nothing(world: App) -> None:
    world.fact()
    key = world.spec()
    assert world.client(AUTHOR).post(f"/spec/specs/{key}/approve").status_code == 403
    author = world.client(AUTHOR)
    epic = author.post("/board/epics", json={"title": "E"}).json()["id"]
    bare = author.post("/spec/specs", json={"epic_id": epic, "name": "Atlas"}).json()["id"]
    assert world.client().post(f"/spec/specs/{bare}/approve").status_code == 409
    assert (world.decisions(), world.due()) == ([], [])


def test_only_facts_of_the_workspace_can_be_named(world: App) -> None:
    key = world.spec()
    with world.factory() as s:
        theirs = make_world_service(s).assert_input(
            RIVAL,
            StatementInput(phrase="runs on", subject_name="Atlas", value="a secret"),
            source_kind=SourceKind.PERSON,
            actor="u9",
        )
        s.commit()
    resp = world.client().post(
        f"/spec/specs/{key}/approve", json={"fact_ids": [str(theirs.fact.id)]}
    )
    assert resp.status_code == 422
    assert world.client().get(f"/spec/specs/{key}").json()["status"] == "draft"
    assert _facts(world, key)["facts"] == []

    _, gate = _run_at_its_spec_gate(world, key)
    at_the_gate = {"decision": "approve", "fact_ids": [str(theirs.fact.id)]}
    resp = world.client().post(f"/approvals/{gate}/decision", json=at_the_gate)
    assert (resp.status_code, world.decisions()) == (422, [])
    assert world.client().get(f"/approvals/{gate}").json()["status"] == "pending"


# --- once, and again when it failed ---------------------------------------- #


def test_approving_twice_records_it_once(world: App) -> None:
    world.fact()
    key = world.spec()
    _, gate = _run_at_its_spec_gate(world, key)
    for _ in range(2):
        assert world.client().post(f"/spec/specs/{key}/approve").status_code == 200
    # The run's gate approves the same version of the same spec.
    assert (
        world.client().post(f"/approvals/{gate}/decision", json={"decision": "approve"}).status_code
        == 200
    )
    assert len(world.decisions()) == 1
    assert world.due() == []


def test_a_new_version_has_an_approval_of_its_own(world: App) -> None:
    world.fact()
    key = world.spec()
    world.client().post(f"/spec/specs/{key}/approve")
    manifest = world.client(AUTHOR).get(f"/spec/specs/{key}").json()
    world.client(AUTHOR).put(f"/spec/specs/{key}", json={**manifest, "name": "Atlas search"})
    assert _facts(world, key)["recorded"] is False

    assert world.client().post(f"/spec/specs/{key}/approve").status_code == 200

    assert sorted(d.links["version"] for d in world.decisions()) == [2, 3]


def _broken(*_: Any, **__: Any) -> None:
    raise RuntimeError("the database went away")


def test_when_recording_fails_the_approval_stands_and_is_tried_again(
    world: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    fact = world.fact()
    key = world.spec()
    with monkeypatch.context() as patched:
        patched.setattr("scf_world.WorldModelService.record_decision", _broken)
        resp = world.client().post(f"/spec/specs/{key}/approve")
        assert (resp.status_code, resp.json()["status"]) == (200, "approved")
        assert world.decisions() == []
        page = _facts(world, key)
        assert (page["recorded"], page["waiting"]) == (False, True)
        [row] = world.due()
        assert (row.attempts, row.error) == (1, "RuntimeError")

        [item] = world.inbox(APPROVER, kind="spec_facts_unrecorded")
        assert (item["link"], item["title"]) == (f"/specs/{key}", f"{key}, version 2")
        assert world.inbox(BYSTANDER, UserRole.ADMIN, "spec_facts_unrecorded") == []

        now = datetime.now(UTC)
        assert settle(world.factory, world.root, now=now) == 0  # not yet its turn
        assert settle(world.factory, world.root, now=now + timedelta(minutes=2)) == 0
        assert world.due()[0].attempts == 2
    world.replace(fact, "Postgres 17")  # learned after the approval

    assert settle(world.factory, world.root, now=now + timedelta(minutes=9)) == 1

    [decision] = world.decisions()
    assert decision.fact_ids == [str(fact)]
    page = _facts(world, key)
    assert (page["recorded"], page["waiting"], world.due()) == (True, False, [])
    assert world.inbox(APPROVER, kind="spec_facts_unrecorded") == []


def test_a_second_approval_never_takes_the_place_of_the_first(
    world: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    fact = world.fact()
    key = world.spec()
    with monkeypatch.context() as patched:
        patched.setattr("scf_world.WorldModelService.record_decision", _broken)
        world.client().post(f"/spec/specs/{key}/approve", json={"fact_ids": [str(fact)]})
    world.fact("Redis 8")

    # The first approval's record is still due: this one records that, not itself.
    assert world.client(BYSTANDER).post(f"/spec/specs/{key}/approve").status_code == 200

    [decision] = world.decisions()
    assert (decision.actor, decision.fact_ids) == (str(APPROVER), [str(fact)])
    assert (decision.links["shown"], world.due()) == (True, [])


def test_a_spec_approved_before_facts_were_recorded_stays_without(world: App) -> None:
    world.fact()
    key = world.spec()
    FileSpecEngine(root=world.root / str(WS)).approve_spec(spec_id_for_key(key))

    assert world.client().post(f"/spec/specs/{key}/approve").status_code == 200

    assert (world.decisions(), world.due()) == ([], [])


def _needs_two(world: App, gate: uuid.UUID) -> None:
    async def both() -> None:
        request = await world.approvals.get(gate, workspace_id=WS)
        request.required_approvals = 2
        await world.approvals._repo.update(request)

    asyncio.run(both())


def test_a_gate_that_asks_for_two_keeps_what_each_approved_on(world: App) -> None:
    first, second = world.fact(), world.fact("Redis 8")
    key = world.spec()
    _, gate = _run_at_its_spec_gate(world, key)
    _needs_two(world, gate)

    def approve(user: uuid.UUID, fact: uuid.UUID) -> Any:
        return world.client(user).post(
            f"/approvals/{gate}/decision", json={"decision": "approve", "fact_ids": [str(fact)]}
        )

    assert approve(APPROVER, first).json()["status"] == "pending"
    assert world.decisions() == []
    assert approve(APPROVER, second).status_code == 409  # one vote each: the first one counts
    assert approve(BYSTANDER, second).json()["status"] == "approved"

    [decision] = world.decisions()
    assert decision.fact_ids == [str(first), str(second)]
    assert [(a["actor"], a["fact_ids"]) for a in decision.links["approvals"]] == [
        (str(APPROVER), [str(first)]),
        (str(BYSTANDER), [str(second)]),
    ]
    assert world.due() == []
    world.replace(first, "Postgres 17")
    # Both approved the spec, so both are told; an admin who didn't is not.
    assert len(world.inbox(APPROVER)) == len(world.inbox(BYSTANDER)) == 1


def _vote(
    world: App, key: str, run: uuid.UUID, user: uuid.UUID, fact: uuid.UUID, *, last: bool
) -> None:
    with world.factory() as s, spec_facts.SpecApproval(s, WS) as approval:
        approval.begin(spec_id_for_key(key), actor=str(user), fact_ids=[fact], workflow_run_id=run)
        approval.voted, approval.approved = True, last


def _approvals(world: App) -> list[tuple[str, list[str]]]:
    [decision] = world.decisions()
    return [(each["actor"], each["fact_ids"]) for each in decision.links["approvals"]]


def test_only_the_votes_at_the_gate_that_approved_count(world: App) -> None:
    first, second = world.fact(), world.fact("Redis 8")
    key = world.spec()
    _vote(world, key, uuid.uuid4(), APPROVER, first, last=False)
    _vote(world, key, uuid.uuid4(), BYSTANDER, second, last=True)
    assert _approvals(world) == [(str(BYSTANDER), [str(second)])]


def test_the_sweep_counts_only_the_votes_at_the_gate_that_approved(world: App) -> None:
    first, second = world.fact(), world.fact("Redis 8")
    key = world.spec()
    run, _ = _run_at_its_spec_gate(world, key)
    _vote(world, key, run, BYSTANDER, second, last=False)
    _vote(world, key, uuid.uuid4(), APPROVER, first, last=False)
    with world.factory() as s:
        gate = ApprovalRequest(
            workspace_id=WS,
            workflow_run_id=run,
            gate=ApprovalGate.SPEC,
            status=ApprovalStatus.APPROVED,
        )
        s.add(gate)
        s.flush()
        s.add(
            ApprovalDecision(
                workspace_id=WS,
                approval_request_id=gate.id,
                approver_user_id=BYSTANDER,
                decision="approve",
            )
        )
        s.commit()
    assert settle(world.factory, world.root, now=datetime.now(UTC) + timedelta(hours=2)) == 1
    assert _approvals(world) == [(str(BYSTANDER), [str(second)])]


@pytest.mark.parametrize(("status", "kept"), [("pending", 1), ("rejected", 0)])
def test_a_first_vote_waits_as_long_as_its_gate(world: App, status: str, kept: int) -> None:
    fact = world.fact()
    key = world.spec()
    run_id, gate = _run_at_its_spec_gate(world, key)
    _needs_two(world, gate)
    vote = {"decision": "approve", "fact_ids": [str(fact)]}
    assert world.client().post(f"/approvals/{gate}/decision", json=vote).status_code == 200
    with world.factory() as s:
        s.add(
            ApprovalRequest(
                workspace_id=WS,
                workflow_run_id=run_id,
                gate=ApprovalGate.SPEC,
                status=ApprovalStatus(status),
            )
        )
        s.commit()

    assert settle(world.factory, world.root, now=datetime.now(UTC) + timedelta(days=3)) == 0

    assert (len(world.due()), world.decisions()) == (kept, [])


def test_an_approval_does_not_hold_up_other_requests(
    world: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The facts are chosen off the event loop."""
    world.fact()
    _, gate = _run_at_its_spec_gate(world, world.spec())
    on_the_loop = []
    pick = spec_facts._pick

    def noted(*args: Any) -> Any:
        try:
            asyncio.get_running_loop()
            on_the_loop.append(True)
        except RuntimeError:
            on_the_loop.append(False)
        return pick(*args)

    monkeypatch.setattr(spec_facts, "_pick", noted)
    assert world.client().get(f"/approvals/{gate}/context").status_code == 200
    resp = world.client().post(f"/approvals/{gate}/decision", json={"decision": "approve"})
    assert resp.status_code == 200, resp.text
    assert on_the_loop == [False, False]


def test_a_process_that_died_after_the_approval_is_made_up_for(
    world: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.fact()
    approved, never = world.spec(), world.spec("Atlas exports")
    with monkeypatch.context() as patched:
        patched.setattr(spec_facts.SpecApproval, "__exit__", lambda *_: None)
        world.client().post(f"/spec/specs/{approved}/approve")
        with world.factory() as s:
            spec_facts.SpecApproval(s, WS).begin(spec_id_for_key(never), actor=str(APPROVER))
    assert len(world.due()) == 2

    later = datetime.now(UTC) + timedelta(minutes=2)
    assert settle(world.factory, world.root, now=later) == 1
    [decision] = world.decisions()
    assert decision.links["spec"] == approved
    # The other one waits an hour for its approval, and is then forgotten.
    assert len(world.due()) == 1
    settle(world.factory, world.root, now=later + timedelta(hours=1))
    assert (len(world.decisions()), world.due()) == (1, [])


def test_facts_that_take_too_long_do_not_hold_up_the_approval(
    world: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    fact = world.fact()
    key = world.spec()
    monkeypatch.setattr(spec_facts, "PICK_SECONDS", 60.0)  # a busy machine can take 5
    with monkeypatch.context() as patched:
        patched.setattr(spec_facts, "PICK_SECONDS", 0.0)
        assert _facts(world, key)["unavailable"] is True
        resp = world.client().post(f"/spec/specs/{key}/approve")
        assert (resp.status_code, world.decisions()) == (200, [])
        assert _facts(world, key)["waiting"] is True
    assert settle(world.factory, world.root, now=datetime.now(UTC) + timedelta(minutes=2)) == 1
    [decision] = world.decisions()
    assert (decision.fact_ids, decision.links["shown"]) == ([str(fact)], False)


def test_a_slow_query_is_cut_off_on_postgres(pg_database: Engine) -> None:
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    with Session(pg_database) as s:
        started = time.monotonic()
        with (
            pytest.raises(DBAPIError, match="statement timeout"),
            s.begin_nested(),
            spec_facts._within(s, 0.2),
        ):
            s.execute(text("SELECT pg_sleep(20)"))
        assert time.monotonic() - started < 10
        # The rest of the transaction has the limit it had.
        assert s.scalar(text("SHOW statement_timeout")) == "0"
        with s.begin_nested(), spec_facts._within(s, 5):
            s.execute(text("SELECT 1"))
        assert s.scalar(text("SHOW statement_timeout")) == "0"


def test_a_spec_is_shown_thirty_facts_at_most(world: App, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spec_facts, "PICK_SECONDS", 60.0)  # a busy machine can take 5
    for n in range(32):
        world.fact(f"node {n}")
    assert len(_facts(world, world.spec())["facts"]) == 30


# --- when a fact changes --------------------------------------------------- #


def test_the_page_says_what_a_fact_was_and_is_and_the_inbox_tells_once(world: App) -> None:
    fact = world.fact(valid_from_text="2024")
    key = world.spec()
    world.client().post(f"/spec/specs/{key}/approve")
    assert world.inbox(APPROVER) == []

    changed = world.replace(fact, "Postgres 17", valid_from_text="2024")

    [row] = _facts(world, key)["facts"]
    assert (row["changed"], row["text"], row["now"]) == (
        True,
        "Atlas runs on Postgres 16 (from 2024)",
        "Atlas runs on Postgres 17 (from 2024)",
    )
    assert row["since"]
    [item] = world.inbox(APPROVER)
    assert item["link"] == f"/specs/{key}"
    assert "Postgres 16" in item["reason"] and "Postgres 17" in item["reason"]
    # The two people of the spec, whatever their role is now; nobody else.
    assert [i["id"] for i in world.inbox(AUTHOR, UserRole.VIEWER)] == [item["id"]]
    assert world.inbox(BYSTANDER, UserRole.ADMIN) == []

    marked = world.client().put(f"/inbox/items/{item['id']}/state", json={"state": "dismissed"})
    assert marked.status_code in (200, 204), marked.text
    # A row that says the same is no news; one that says something else is.
    newer = world.replace(changed, "Postgres 17", valid_from_text="2024", confidence=0.5)
    assert [i for i in world.inbox(APPROVER) if i["state"] == "open"] == []
    # Nor is one that got a relation of the vocabulary and keeps its words.
    with world.factory() as s:
        make_world_service(s).create_relation(
            WS, key="runs_on", label="runs on", kind=RelationKind.STATE, range_class="value"
        )
        s.commit()
    newer = world.replace(newer, "Postgres 17", valid_from_text="2024", predicate_key="runs_on")
    assert [i for i in world.inbox(APPROVER) if i["state"] == "open"] == []
    world.replace(newer, "Postgres 18", valid_from_text="2024")
    [open_item] = [i for i in world.inbox(APPROVER) if i["state"] == "open"]
    assert open_item["id"] != item["id"]


def test_a_change_that_does_not_matter_tells_nobody(world: App) -> None:
    fact = world.fact(valid_from_text="2024")
    key = world.spec()
    world.client().post(f"/spec/specs/{key}/approve")

    world.replace(fact, "Postgres 16", confidence=0.6, valid_from_text="2024-03")

    [row] = _facts(world, key)["facts"]
    assert (row["changed"], row["now"]) == (False, None)
    assert world.inbox(APPROVER) == world.inbox(AUTHOR) == []
    with world.factory() as s:
        assert changed_since_approval(s, workspace_id=WS, spec_id=spec_id_for_key(key)) is None


def test_a_withdrawn_fact_no_longer_stands(world: App) -> None:
    fact = world.fact()
    key = world.spec()
    world.client().post(f"/spec/specs/{key}/approve")
    with world.factory() as s:
        make_world_service(s).retract(WS, fact, actor="u1")
        s.commit()

    [row] = _facts(world, key)["facts"]
    assert (row["changed"], row["now"]) == (True, None)
    [item] = world.inbox(APPROVER)
    assert "no longer stands" in item["reason"]


def test_a_pull_request_gets_a_number_and_a_link_and_no_fact(
    world: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fact can come from a private document, and SCF can't remove it from a code host."""
    monkeypatch.setattr(get_settings(), "public_url", "https://scf.example.com/")
    facts = [world.fact(), world.fact("Redis 8")]
    key = world.spec()
    world.client().post(f"/spec/specs/{key}/approve")

    def said() -> str:
        with world.factory() as s:
            changed = changed_since_approval(s, workspace_id=WS, spec_id=spec_id_for_key(key))
        assert changed is not None
        return changed[0]

    page = f"https://scf.example.com/specs/{key}"
    rest = f"behind this change's spec changed since the spec was approved: {page}"
    world.replace(facts[0], "Postgres 17")
    assert said() == f"A fact {rest}"
    world.replace(facts[1], "Redis 9")
    assert said() == f"2 facts {rest}"


def test_removing_a_fact_keeps_the_approval_it_was_behind(world: App) -> None:
    """Its value is a word of the approval's title too: "version 2 approved"."""
    fact = world.fact("2")
    key = world.spec()
    world.client().post(f"/spec/specs/{key}/approve")
    [before] = world.decisions()
    assert "version 2 " in before.title
    with world.factory() as s:
        service = make_world_service(s)
        plan = plan_removal(service, WS, fact)
        remove_fact(service, WS, fact, digest=plan.digest, reason_kind="other", actor="u1")
        s.commit()

    [after] = world.decisions()
    assert (after.title, after.links) == (before.title, before.links)
    assert len(world.inbox(APPROVER)) == 1


def test_an_approval_that_a_removal_blanked_can_still_be_read(world: App) -> None:
    fact = world.fact()
    key = world.spec()
    world.client().post(f"/spec/specs/{key}/approve")
    world.replace(fact, "Postgres 17")
    with world.factory() as s:
        [decision] = world.decisions()
        s.add(
            WorldRemoval(
                workspace_id=WS,
                request_id=uuid.uuid4(),
                target_table="world_decision",
                target_id=decision.id,
                actor="u1",
                reason_kind="other",
                fingerprints={},
            )
        )
        s.flush()
        s.execute(update(WorldDecision).values(**REMOVAL_BLANKS["world_decision"]))
        s.commit()
        changed = changed_since_approval(s, workspace_id=WS, spec_id=spec_id_for_key(key))
    assert changed is not None
    assert changed[0].endswith(f"/specs/{key}")
    assert len(world.inbox(APPROVER)) == len(world.inbox(AUTHOR)) == 1
    assert world.inbox(BYSTANDER) == []


def test_the_inbox_reads_the_same_whatever_the_number_of_specs(world: App) -> None:
    """One look for all approvals: an inbox of many specs costs no more queries."""

    def queries() -> int:
        seen: list[str] = []
        engine = world.factory.kw["bind"]
        event.listen(engine, "before_cursor_execute", note := lambda *a: seen.append(a[2]))
        with world.factory() as s:
            spec_facts.inbox_items(s, WS, APPROVER)
        event.remove(engine, "before_cursor_execute", note)
        return len(seen)

    world.fact()
    world.client().post(f"/spec/specs/{world.spec()}/approve")
    one = queries()
    for _ in range(3):
        world.client().post(f"/spec/specs/{world.spec()}/approve")
    assert queries() == one


def test_the_store_the_sweep_reads_is_the_one_the_api_writes(world: App) -> None:
    key = world.spec()
    manifest = FileSpecEngine(root=world.root / str(WS)).read_manifest(spec_id_for_key(key))
    assert manifest.id == key
