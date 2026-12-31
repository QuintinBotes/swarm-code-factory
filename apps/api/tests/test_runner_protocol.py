"""The runner protocol (#208): a scripted HTTP client leases a parked run and reports back."""

from __future__ import annotations

import base64
import json
import sys
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

import scf_api.auth.service as auth_service_module
from scf_api.auth.service import AuthService
from scf_api.main import create_app
from scf_api.routers.agent import get_agent_enqueue, get_agent_runner, get_external_prepare
from scf_api.routers.run_events import get_run_event_session_factory
from scf_api.routers.runner import get_close_out_enqueue
from scf_api.services import external_runs
from scf_api.services.external_runs import LEASE_EXPIRED, expire_leases, lease_run
from scf_api.settings import DURABLE_STORE_BACKENDS, Settings, get_settings
from scf_auth.tokens import encode_session_jwt
from scf_contracts.auth import SessionClaims
from scf_contracts.enums import UserRole
from scf_db.models import (
    AgentRun,
    AgentRunEvent,
    ExternalRun,
    ExternalRunner,
    ExternalRunnerOptIn,
    FactoryPause,
    Project,
    RepositoryConnection,
    Task,
    User,
    WorkflowRun,
    Workspace,
)
from scf_db.models.audit import AuditLog
from scf_db.models.enums import RunStatus

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests" / "security"))
from route_matrix import routes, url

SECRET = "runner-protocol-test-secret"
WS = uuid.UUID("00000000-0000-0000-0000-00000000b081")
OTHER_WS = uuid.UUID("00000000-0000-0000-0000-00000000b082")
OWNER = uuid.UUID("00000000-0000-0000-0000-00000000b083")
STRANGER = uuid.UUID("00000000-0000-0000-0000-00000000b084")  # OTHER_WS
VIEWER = uuid.UUID("00000000-0000-0000-0000-00000000b085")
MESSAGE = {"type": "agent.message", "summary": "thinking", "payload": {"text": "hello"}}


def bearer(user: uuid.UUID, ws: uuid.UUID = WS, role: UserRole = UserRole.MEMBER) -> dict[str, str]:
    now = int(time.time())
    claims = SessionClaims(sub=user, wsid=ws, role=role, email="p@a.test", exp=now + 600, iat=now)
    return {"Authorization": f"Bearer {encode_session_jwt(claims, secret=SECRET)}"}


@pytest.fixture
def auth(monkeypatch: pytest.MonkeyPatch) -> AuthService:
    service = AuthService(secret_key=b"6" * 32, auth_secret=SECRET)
    monkeypatch.setattr(auth_service_module, "_default_service", service)
    return service


@pytest.fixture
def db(workflow_db: Any) -> Any:
    with workflow_db.factory() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.add(Workspace(id=OTHER_WS, name="Other", slug="other"))
        s.flush()
        s.add(User(id=OWNER, workspace_id=WS, email="o@a.test", role=UserRole.MEMBER))
        s.add(User(id=VIEWER, workspace_id=WS, email="v@a.test", role=UserRole.VIEWER))
        s.add(User(id=STRANGER, workspace_id=OTHER_WS, email="s@b.test", role=UserRole.MEMBER))
        s.commit()
    return workflow_db


class Api:
    """The scripted runner and the person who starts runs, over HTTP."""

    def __init__(self, client: TestClient, enqueued: list[Any], auth: AuthService) -> None:
        self.http = client
        self.auth = auth
        self.enqueued = enqueued
        #: The runs whose bundle was handed to the worker.
        self.closing: list[uuid.UUID] = []

    def start(self, **body: Any) -> uuid.UUID:
        resp = self.http.post(
            "/agent/runs",
            headers=bearer(OWNER),
            json={"objective": "fix it", "execution_target": "external_runner", **body},
        )
        assert resp.status_code == 202, resp.text
        return uuid.UUID(resp.json()["run_id"])

    def token(self, user: uuid.UUID, ws: uuid.UUID, *scopes: str) -> dict[str, str]:
        """A personal token with ``scopes`` beside ``read``."""
        _, token = self.auth.api_keys.mint(
            workspace_id=ws,
            name="runner",
            role=UserRole.VIEWER,
            user_id=user,
            scopes=["read", *scopes],
            surface="cli",
        )
        return {"Authorization": f"Bearer {token}"}

    def register(self, user: uuid.UUID = OWNER, ws: uuid.UUID = WS) -> str:
        headers = self.token(user, ws, "runs:execute", "runners:register")
        resp = self.http.post("/runner/registrations", headers=headers, json={"name": "laptop"})
        assert resp.status_code == 201, resp.text
        assert resp.json()["observed_by"] == f"runner:{resp.json()['id']}"
        return str(resp.json()["id"])

    def lease(
        self, runner: str, run: uuid.UUID | None = None, user: uuid.UUID = OWNER, ws: uuid.UUID = WS
    ) -> Any:
        body = {"runner_id": runner, **({"run_id": str(run)} if run else {})}
        return self.http.post("/runner/leases", headers=bearer(user, ws), json=body)

    def leased(self) -> tuple[uuid.UUID, str, str]:
        run, runner = self.start(), self.register()
        resp = self.lease(runner, run)
        assert resp.status_code == 200, resp.text
        return run, runner, resp.json()["token"]

    def post(self, run: uuid.UUID, what: str, token: str, body: Any = None) -> Any:
        headers = {"Authorization": f"Bearer {token}"}
        return self.http.post(f"/runner/runs/{run}/{what}", headers=headers, json=body)


@pytest.fixture
def api(auth: AuthService, db: Any) -> Iterator[Api]:
    settings = Settings(
        ratelimit_enabled=False, public_leaderboard_enabled=True, runner_protocol_enabled=True
    )
    app = db.install(create_app(settings))
    enqueued: list[Any] = []
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_agent_runner] = lambda: None
    app.dependency_overrides[get_agent_enqueue] = lambda: enqueued.append
    app.dependency_overrides[get_run_event_session_factory] = lambda: db.factory
    with TestClient(app) as client:
        scripted = Api(client, enqueued, auth)
        app.dependency_overrides[get_external_prepare] = lambda: enqueued.append
        app.dependency_overrides[get_close_out_enqueue] = lambda: scripted.closing.append
        yield scripted


def _run(db: Any, run: uuid.UUID) -> AgentRun:
    with db.factory() as s:
        row = s.get(AgentRun, run)
        assert row is not None
        return row


def _events(db: Any, run: uuid.UUID) -> list[AgentRunEvent]:
    with db.factory() as s:
        stmt = select(AgentRunEvent).where(AgentRunEvent.run_id == run).order_by(AgentRunEvent.seq)
        return list(s.scalars(stmt))


# --- criteria 1 and 2: the switch -------------------------------------------- #


def _table(**settings: Any) -> set[tuple[str, str]]:
    return {(method, path) for method, path, _ in routes(create_app(Settings(**settings)))}


def test_without_the_switch_no_runner_route_is_registered() -> None:
    off, on = _table(), _table(runner_protocol_enabled=True)
    assert on - off == {
        ("GET", "/runner/opt-in"),
        ("PUT", "/runner/opt-in"),
        ("GET", "/runner/registrations"),
        ("POST", "/runner/registrations"),
        ("DELETE", "/runner/registrations/{runner_id}"),
        ("POST", "/runner/leases"),
        ("POST", "/runner/runs/{run_id}/renew"),
        ("POST", "/runner/runs/{run_id}/events"),
        ("POST", "/runner/runs/{run_id}/result"),
    }
    assert off < on


def test_without_the_switch_a_run_for_a_runner_is_refused(auth: AuthService, db: Any) -> None:
    app = db.install(create_app(Settings(ratelimit_enabled=False)))
    app.dependency_overrides[get_agent_runner] = lambda: None
    with TestClient(app) as client:
        body = {"objective": "fix it", "execution_target": "external_runner"}
        resp = client.post("/agent/runs", headers=bearer(OWNER), json=body)
    assert (resp.status_code, resp.json()["detail"]) == (409, "external_runner_disabled")
    with db.factory() as s:
        assert s.scalars(select(AgentRun)).all() == []


# --- criterion 3: parking ----------------------------------------------------- #


def test_only_a_run_for_a_runner_is_parked(api: Api, db: Any) -> None:
    parked = api.start()
    assert api.enqueued == []
    assert _run(db, parked).status is RunStatus.PENDING
    # The target is the validated field, never a context key a caller sends.
    ordinary = api.start(execution_target="worker", context={"execution_target": "external_runner"})
    assert [o.context["agent_run_id"] for o in api.enqueued] == [str(ordinary)]
    with db.factory() as s:
        rows = s.scalars(select(ExternalRun)).all()
        assert [(r.agent_run_id, r.started_by, r.runner_id) for r in rows] == [
            (parked, OWNER, None)
        ]


@pytest.mark.parametrize(
    ("body", "status", "detail"),
    [
        ({"execution_mode": "supervised_multi_agent"}, 409, "external_run_unsupported"),
        ({"restricted_actions": ["shell"]}, 409, "external_run_unsupported"),
        ({"repo_targets": [{"repo": r} for r in "ab"]}, 409, "multi_repository_route"),
        ({"tracker_ref": "github_issues:acme/w#1"}, 422, "not a tracker_ref"),
        ({"execution_target": "laptop"}, 422, "execution_target"),
    ],
)
def test_what_only_the_worker_applies_is_refused_and_nothing_is_parked(
    api: Api, db: Any, body: dict[str, Any], status: int, detail: str
) -> None:
    resp = api.http.post(
        "/agent/runs",
        headers=bearer(OWNER),
        json={"objective": "x", "execution_target": "external_runner", **body},
    )
    assert resp.status_code == status, resp.text
    assert detail in resp.text
    with db.factory() as s:
        assert s.scalars(select(AgentRun)).all() == []


def _board_task(db: Any, **kw: Any) -> str:
    with db.factory() as s:
        project = Project(workspace_id=WS, name="Core", key="CORE")
        s.add(project)
        s.add(RepositoryConnection(workspace_id=WS, repo_id="acme/w", name="acme/w"))
        s.flush()
        task = Task(workspace_id=WS, project_id=project.id, key="CORE-1", title="Widgets", **kw)
        s.add(task)
        s.commit()
        return str(task.id)


def test_a_governed_run_is_parked_by_its_workflow_and_not_before(
    api: Api, db: Any, fake_temporal: Any
) -> None:
    """#264: the workflow starts with its gates; its agent step parks the run."""
    body = {"task_id": _board_task(db), "repo_targets": [{"repo": "acme/w"}]}
    api.start(**body)
    assert api.enqueued == [] and len(fake_temporal.started) == 1
    with db.factory() as s:
        [run] = s.scalars(select(WorkflowRun)).all()
        assert run.context["trigger"]["execution_target"] == "external_runner"
        assert run.context["trigger"]["started_by"] == f"user:{OWNER}"
        assert s.scalars(select(ExternalRun)).all() == []


def test_a_governed_run_whose_task_a_runner_would_ignore_is_refused(
    api: Api, db: Any, fake_temporal: Any
) -> None:
    task = _board_task(db, restricted_actions=["run_command"])
    body = {
        "objective": "x",
        "execution_target": "external_runner",
        "task_id": task,
        "repo_targets": [{"repo": "acme/w"}],
    }
    resp = api.http.post("/agent/runs", headers=bearer(OWNER), json=body)
    assert resp.status_code == 409
    assert "external_run_unsupported: restricted_actions" in resp.json()["detail"]
    assert fake_temporal.started == []


@pytest.mark.parametrize("on_the_task", [False, True])
def test_a_governed_run_over_several_repositories_is_not_for_a_runner(
    api: Api, db: Any, fake_temporal: Any, on_the_task: bool
) -> None:
    """A lease names one repository, so a second one's change would be lost (#381)."""
    both = [{"repo": "acme/w"}, {"repo": "acme/v", "role": "secondary"}]
    task = _board_task(db, **({"repo_targets": both} if on_the_task else {}))
    with db.factory() as s:
        s.add(RepositoryConnection(workspace_id=WS, repo_id="acme/v", name="acme/v"))
        s.commit()
    body = {
        "objective": "x",
        "execution_target": "external_runner",
        "task_id": task,
        "repo_targets": both,
    }
    resp = api.http.post("/agent/runs", headers=bearer(OWNER), json=body)
    assert resp.status_code == 409
    assert "external_run_unsupported: repo_targets" in resp.json()["detail"]
    assert fake_temporal.started == []


def test_a_lease_carries_what_an_earlier_attempt_left_and_no_key_of_scf(api: Api, db: Any) -> None:
    run, runner = api.start(), api.register()
    with db.factory() as s:
        row = s.get(AgentRun, run)
        own = {"policy_commit": "c", "workflow_run_id": "w", "repo_path": "/srv/mirrors/x"}
        guidance = {"approved_plan": {"steps": ["a"]}, "failing_checks": [{"name": "tests"}]}
        row.inputs = {**row.inputs, "context": {**own, **guidance}}
        s.commit()
    leased = api.lease(runner, run).json()
    assert (leased["context"], leased["guidance"]) == ({}, guidance)


def test_a_result_names_the_tests_of_each_criterion(api: Api, db: Any) -> None:
    run, _, token = api.leased()
    refused = (
        {"AC-1": {"tests": ["t"] * 11}},
        {"AC-1": {"tests": ["a\x00b"]}},
        {"AC-1": {"kind": "trust me"}},
        {"AC-1": {"verdict": "proven"}},
    )
    for proof in refused:
        body = {"status": "succeeded", "criterion_proof": proof}
        assert api.post(run, "result", token, body).status_code == 422, proof
    body = {"status": "succeeded", "criterion_proof": {"AC-1": {"tests": ["tests/test_a.py::t"]}}}
    assert api.post(run, "result", token, body).status_code == 204
    assert _run(db, run).output["artifacts"]["criterion_proof"] == {
        "AC-1": {"kind": "change", "tests": ["tests/test_a.py::t"]}
    }


# --- criterion 4: leasing ------------------------------------------------------ #


def test_a_runner_leases_one_parked_run_once(api: Api, db: Any) -> None:
    context = {"hint": "small", "repo_path": "/srv/mirrors/x"}
    run = api.start(context=context, acceptance_criteria=[{"id": "AC-1", "text": "it works"}])
    runner = api.register()
    resp = api.lease(runner)
    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "no-store"
    leased = resp.json()
    assert leased["run_id"] == str(run)
    assert leased["objective"] == "fix it"
    assert leased["context"] == {"hint": "small"}  # none of SCF's own keys
    assert [c["id"] for c in leased["acceptance_criteria"]] == ["AC-1"]
    left = datetime.fromisoformat(leased["expires_at"]) - datetime.now(UTC)
    assert timedelta(0) < left <= timedelta(seconds=300)
    row = _run(db, run)
    assert row.status is RunStatus.RUNNING and row.started_at is not None

    for other in (runner, api.register()):
        again = api.lease(other, run)
        assert (again.status_code, again.json()) == (409, {"detail": "this run cannot be leased"})
        assert api.lease(other).status_code == 204  # nothing else is parked
    started = _events(db, run)
    assert [(e.type, e.observed_by) for e in started] == [("thread.started", "forge")]


def test_only_one_of_two_racing_runners_wins(
    api: Api, db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, first, second = api.start(), api.register(), api.register()
    real = external_runs.pauses_in_force
    won: list[Any] = []

    def meanwhile(*args: Any) -> Any:  # the other runner leases between the read and the update
        monkeypatch.setattr(external_runs, "pauses_in_force", real)
        won.append(api.lease(second, run).status_code)
        return real(*args)

    monkeypatch.setattr(external_runs, "pauses_in_force", meanwhile)
    with db.factory() as s:
        runner = s.get(ExternalRunner, uuid.UUID(first))
        assert lease_run(s, runner, run_id=run, seconds=60) is None
    assert won == [200]
    with db.factory() as s:
        assert s.scalars(select(ExternalRun)).one().runner_id == uuid.UUID(second)


def test_a_lease_stays_in_its_workspace_and_with_the_runners_owner(api: Api) -> None:
    run, runner = api.start(), api.register()
    theirs = api.register(STRANGER, OTHER_WS)
    unknown = api.lease(theirs, uuid.uuid4(), STRANGER, OTHER_WS)
    foreign = api.lease(theirs, run, STRANGER, OTHER_WS)
    assert foreign.status_code == unknown.status_code == 409
    assert foreign.json() == unknown.json()
    assert api.lease(theirs, None, STRANGER, OTHER_WS).status_code == 204
    assert api.lease(runner, run, STRANGER, OTHER_WS).status_code == 404  # not their runner
    assert api.lease(runner, run).status_code == 200


def test_registering_needs_a_personal_token_with_the_runner_scope(
    api: Api, auth: AuthService, db: Any
) -> None:
    _, unbound = auth.bootstrap_key(workspace_id=WS, name="ci", role=UserRole.ADMIN)
    _, agent = auth.mint_agent_token(workspace_id=WS, name="run", user_id=OWNER)
    _, own_key = auth.bootstrap_key(workspace_id=WS, name="me", role=UserRole.ADMIN, user_id=OWNER)
    credentials = [
        bearer(OWNER),  # a session, and an unscoped key of the same person
        {"Authorization": f"Bearer {own_key}"},
        api.token(OWNER, WS, "runs:execute"),
        api.token(OWNER, WS),
        bearer(VIEWER, role=UserRole.VIEWER),
        {"Authorization": f"Bearer {unbound}"},
        {"Authorization": f"Bearer {agent}"},
        bearer(uuid.uuid4()),  # a session of someone who is not in the workspace
    ]
    for headers in credentials:
        resp = api.http.post("/runner/registrations", headers=headers, json={"name": "x"})
        assert resp.status_code == 403, resp.text
    # Its owner may no longer start runs, so the token opens nothing.
    demoted = api.token(VIEWER, WS, "runs:execute", "runners:register")
    resp = api.http.post("/runner/registrations", headers=demoted, json={"name": "x"})
    assert resp.status_code == 401, resp.text
    with db.factory() as s:
        assert s.scalars(select(ExternalRunner)).all() == []


def test_a_paused_factory_leases_nothing(api: Api, db: Any) -> None:
    run, runner = api.start(), api.register()
    with db.factory() as s:
        now = datetime.now(UTC)
        s.add(FactoryPause(workspace_id=WS, paused_by="user:x", paused_at=now, reason="stop"))
        s.commit()
    assert api.lease(runner, run).status_code == 409
    assert _run(db, run).status is RunStatus.PENDING


# --- criterion 5: events ------------------------------------------------------- #


def test_the_runners_events_are_stored_as_its_report(api: Api, db: Any) -> None:
    run, runner, token = api.leased()
    me = f"runner:{runner}"
    events = [
        {**MESSAGE, "payload": {"text": "key ghp_" + "a" * 30, "gated_by": "forge"}},
        {"type": "permission.granted", "summary": "allowed", "gated": True},
        {"type": "tool.completed", "summary": "ran", "event_id": "e-3"},
    ]
    assert api.post(run, "events", token, {"events": events}).status_code == 204
    again = {"events": [events[2]]}
    assert api.post(run, "events", token, again).status_code == 204  # stored once

    rows = _events(db, run)[1:]
    assert [(e.seq, e.type, e.observed_by, e.enforcement, e.payload["gated_by"]) for e in rows] == [
        (2, "agent.message", me, "observed", "none"),
        (3, "permission.granted", me, "observed", me),
        (4, "tool.completed", me, "observed", "none"),
    ]
    assert "ghp_" not in rows[0].payload["text"]

    assert api.post(run, "result", token, {"status": "succeeded"}).status_code == 204
    stream = api.http.get(f"/agent/runs/{run}/events", headers=bearer(OWNER)).text
    sent = [json.loads(line[6:]) for line in stream.splitlines() if line.startswith("data: ")]
    assert [e["seq"] for e in sent] == [1, 2, 3, 4, 5]
    assert [e["enforceable"] for e in sent if e["observed_by"] == me] == [False] * 4


@pytest.mark.parametrize(
    "event",
    [
        {**MESSAGE, "observed_by": "forge"},
        {**MESSAGE, "enforceable": True},
        {**MESSAGE, "type": "tool.invented"},
        {**MESSAGE, "type": "thread.completed"},
        {**MESSAGE, "type": "artifact.created"},
        {**MESSAGE, "gated": True},
        {**MESSAGE, "payload": {"text": "a\x00b"}},
        {**MESSAGE, "summary": "a\x00b"},
        {**MESSAGE, "payload": {"text": "a" * 70_000}},
    ],
    ids=[
        "observer",
        "enforceable",
        "unknown-type",
        "terminal",
        "artifact",
        "gated-message",
        "nul",
        "nul-summary",
        "large",
    ],
)
def test_an_event_a_runner_may_not_report_is_refused(
    api: Api, db: Any, event: dict[str, Any]
) -> None:
    run, _, token = api.leased()
    resp = api.post(run, "events", token, {"events": [MESSAGE, event]})
    assert resp.status_code == 422, resp.text
    assert len(_events(db, run)) == 1  # only the start: a refused batch stores nothing


def test_the_text_of_an_escaped_nul_is_not_a_nul(api: Api, db: Any) -> None:
    run, _, token = api.leased()
    event = {**MESSAGE, "payload": {"text": r"print('\u0000')"}}
    assert api.post(run, "events", token, {"events": [event]}).status_code == 204
    assert _events(db, run)[1].payload["text"] == r"print('\u0000')"


def test_a_run_holds_a_bounded_number_of_events(
    api: Api, db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("scf_api.routers.runner.MAX_RUN_EVENTS", 2)
    run, _, token = api.leased()
    assert api.post(run, "events", token, {"events": [MESSAGE]}).status_code == 204
    assert api.post(run, "events", token, {"events": [MESSAGE]}).status_code == 409
    assert len(_events(db, run)) == 2


# --- criterion 6: the result --------------------------------------------------- #


@pytest.mark.parametrize(
    ("status", "event"),
    [
        ("succeeded", "thread.completed"),
        ("failed", "thread.failed"),
        ("escalated", "thread.failed"),
        ("cancelled", "thread.failed"),
    ],
)
def test_a_result_ends_the_run_once(api: Api, db: Any, status: str, event: str) -> None:
    run, runner, token = api.leased()
    body = {"status": status, "summary": "done with ghp_" + "b" * 30}
    assert api.post(run, "result", token, body).status_code == 204
    row = _run(db, run)
    assert row.status.value == status and row.completed_at is not None
    assert row.output["artifacts"] == {"executed_by": f"runner:{runner}", "governance": "none"}
    assert "ghp_" not in json.dumps(row.output)
    last = _events(db, run)[-1]
    assert (last.type, last.observed_by) == (event, f"runner:{runner}")

    # A runner that lost the answer repeats the result; another result is refused.
    assert api.post(run, "result", token, body).status_code == 204
    assert api.post(run, "result", token, {"status": "failed"}).status_code == 409
    # For everything else the token died with the lease.
    assert api.post(run, "renew", token).status_code == 401
    assert api.post(run, "events", token, {"events": [MESSAGE]}).status_code == 401
    assert _run(db, run).status.value == status
    assert len(_events(db, run)) == 2
    assert api.lease(runner, run).status_code == 409
    read = api.http.get(f"/agent/runs/{run}", headers=bearer(OWNER)).json()
    assert read["status"] == status


def test_an_expired_lease_takes_no_result_even_a_repeated_one(api: Api, db: Any) -> None:
    run, _, token = api.leased()
    with db.factory() as s:
        expire_leases(s, now=datetime.now(UTC) + timedelta(seconds=301))
    for _ in range(2):
        assert api.post(run, "result", token, {"status": "succeeded"}).status_code == 401
    assert _run(db, run).status is RunStatus.FAILED


def test_a_person_lists_and_removes_their_own_runners(api: Api, db: Any) -> None:
    run, runner, token = api.leased()
    second = api.register()
    theirs = api.register(STRANGER, OTHER_WS)

    def listed(user: uuid.UUID = OWNER, ws: uuid.UUID = WS) -> list[str]:
        resp = api.http.get("/runner/registrations", headers=bearer(user, ws))
        assert resp.status_code == 200, resp.text
        return [row["id"] for row in resp.json()]

    def remove(which: str, user: uuid.UUID = OWNER) -> int:
        path = f"/runner/registrations/{which}"
        return int(api.http.delete(path, headers=bearer(user)).status_code)

    with db.factory() as s:
        colleague = User(workspace_id=WS, email="c@a.test", role=UserRole.ADMIN)
        s.add(colleague)
        s.commit()
    assert set(listed()) == {runner, second}
    assert listed(colleague.id) == [] and listed(STRANGER, OTHER_WS) == [theirs]
    assert remove(runner, colleague.id) == remove(theirs) == 404

    assert remove(runner) == 204
    assert remove(runner) == 404
    assert listed() == [second]
    # It leases nothing more, and the lease it held is void.
    assert api.lease(runner, api.start()).status_code == 404
    assert api.post(run, "renew", token).status_code == 401
    assert api.post(run, "result", token, {"status": "succeeded"}).status_code == 401
    with db.factory() as s:
        [entry] = s.scalars(select(AuditLog).where(AuditLog.action == "external_runner.removed"))
        assert (entry.actor_id, entry.target_id) == (OWNER, uuid.UUID(runner))


def test_of_two_results_at_once_one_counts(api: Api, db: Any) -> None:
    run, _, token = api.leased()
    with db.factory() as s:
        caller = external_runs.verify_runner_token(s, token, run)
        assert caller is not None
        assert external_runs.claim_end(s, caller) is True
        assert external_runs.claim_end(s, caller) is False


# --- criterion 7: expiry ------------------------------------------------------- #


def test_a_lease_that_is_not_renewed_ends_the_run_as_failed(api: Api, db: Any) -> None:
    run, runner, token = api.leased()
    parked = api.start()
    with db.factory() as s:
        assert expire_leases(s) == 0  # live
        later = datetime.now(UTC) + timedelta(seconds=301)
        assert expire_leases(s, now=later) == 1
        assert expire_leases(s, now=later) == 0
    row = _run(db, run)
    assert row.status is RunStatus.FAILED
    assert row.output["stop_detail"] == row.output["error"] == LEASE_EXPIRED
    last = _events(db, run)[-1]
    assert (last.type, last.observed_by, last.summary) == ("thread.failed", "forge", LEASE_EXPIRED)
    assert api.enqueued == []  # not retried
    assert api.lease(runner, run).status_code == 409  # nor leased again
    assert api.post(run, "events", token, {"events": [MESSAGE]}).status_code == 401
    assert _run(db, parked).status is RunStatus.PENDING


def test_a_renewed_lease_lives_on(api: Api, db: Any) -> None:
    run, _, token = api.leased()
    soon = datetime.now(UTC) + timedelta(seconds=5)
    with db.factory() as s:
        s.execute(update(ExternalRun).values(expires_at=soon))
        s.commit()
    renewed = api.post(run, "renew", token)
    assert renewed.status_code == 200
    assert datetime.fromisoformat(renewed.json()["expires_at"]) > soon
    with db.factory() as s:
        assert expire_leases(s, now=soon + timedelta(seconds=1)) == 0


def test_a_result_the_api_never_recorded_ends_with_the_lease(api: Api, db: Any) -> None:
    run, _, token = api.leased()
    with db.factory() as s:
        caller = external_runs.verify_runner_token(s, token, run)
        assert caller is not None and external_runs.claim_end(s, caller)  # and the API stops here
        assert expire_leases(s, now=datetime.now(UTC) + timedelta(seconds=301)) == 1
    assert _run(db, run).status is RunStatus.FAILED


# --- a repository run, and the bundle its result carries (#261) ------------------ #


def _repo_run(api: Api, db: Any) -> tuple[uuid.UUID, str]:
    """A leased run with a repository target, as the worker leaves it once prepared."""
    with db.factory() as s:
        s.add(
            RepositoryConnection(
                workspace_id=WS,
                provider="github",
                repo_id="acme/app",
                name="acme/app",
                default_branch="main",
            )
        )
        s.commit()
    run, runner = api.start(repo_targets=[{"repo": "acme/app"}]), api.register()
    assert [o.context["agent_run_id"] for o in api.enqueued] == [str(run)]  # to be prepared
    assert api.lease(runner).status_code == 204
    assert api.lease(runner, run).status_code == 409
    with db.factory() as s:
        s.execute(
            update(ExternalRun)
            .where(ExternalRun.agent_run_id == run)
            .values(base_branch="main", base_commit="a" * 40, branch="scf/run-1")
        )
        s.commit()
    resp = api.lease(runner, run)
    assert resp.status_code == 200, resp.text
    lease = resp.json()
    assert (lease["repo"], lease["base_branch"]) == ("acme/app", "main")
    assert lease["host"] == "github.com"
    for read in ("/agent/runs", f"/agent/runs/{run}"):
        body = api.http.get(read, headers=bearer(OWNER)).json()
        shown = body[0] if isinstance(body, list) else body
        assert (shown["repository"], shown["host"]) == ("acme/app", "github.com")
    assert (lease["base_commit"], lease["branch"]) == ("a" * 40, "scf/run-1")
    token = lease.pop("token")
    assert token not in resp.text.replace(token, "", 1)
    assert "token" not in json.dumps(lease)
    return run, token


def _encoded(data: bytes) -> str:
    return base64.b64encode(data).decode()


def test_a_bundle_waits_for_the_worker_with_its_result(api: Api, db: Any) -> None:
    run, token = _repo_run(api, db)
    body = {"status": "succeeded", "summary": "done", "bundle": _encoded(b"PACK")}
    assert api.post(run, "result", token, body).status_code == 204
    assert api.closing == [run]
    with db.factory() as s:
        row = s.scalar(select(ExternalRun).where(ExternalRun.agent_run_id == run))
        assert row.bundle == b"PACK" and row.ended_at
        assert row.result["artifacts"]["executed_by"] == f"runner:{row.runner_id}"
        # The close-out ends the run, not the end of the lease.
        assert expire_leases(s, now=datetime.now(UTC) + timedelta(days=1)) == 0
    assert _run(db, run).completed_at is None
    assert api.post(run, "result", token, body).status_code == 204
    other = {**body, "bundle": _encoded(b"OTHER")}
    assert api.post(run, "result", token, other).status_code == 409
    assert api.closing == [run]  # handed over once


def test_a_repository_run_without_a_bundle_ends_as_before(api: Api, db: Any) -> None:
    run, token = _repo_run(api, db)
    assert api.post(run, "result", token, {"status": "succeeded"}).status_code == 204
    assert _run(db, run).status is RunStatus.SUCCEEDED and api.closing == []


@pytest.mark.parametrize(
    ("bundle", "status"),
    [
        (_encoded(b"x" * 101), 413),
        ("not base64!", 422),
        ("", 422),
    ],
)
def test_a_refused_bundle_leaves_the_run_leased(
    api: Api, db: Any, monkeypatch: pytest.MonkeyPatch, bundle: str, status: int
) -> None:
    run, token = _repo_run(api, db)
    settings = Settings(runner_protocol_enabled=True, runner_bundle_max_bytes=100)
    api.http.app.dependency_overrides[get_settings] = lambda: settings  # type: ignore[attr-defined]
    resp = api.post(run, "result", token, {"status": "succeeded", "bundle": bundle})
    assert resp.status_code == status, resp.text
    assert _run(db, run).status is RunStatus.RUNNING and api.closing == []
    assert api.post(run, "renew", token).status_code == 200


def test_what_a_runner_says_of_its_run_is_stored_as_its_report(api: Api, db: Any) -> None:
    run, _, token = api.leased()
    report = {
        "model": "m-1",
        "tool_calls": ["edit_file", "ghp_" + "c" * 36, "edit_file"],
        "isolation": "vm",
    }
    body = {"status": "succeeded", "attestation": report}
    assert api.post(run, "result", token, body).status_code == 204
    stored = _run(db, run).output["artifacts"]["runner_reported"]
    assert (stored["model"], stored["isolation"]) == ("m-1", "vm")
    assert [stored["tool_calls"][0], stored["tool_calls"][2]] == ["edit_file"] * 2
    assert "ghp_" not in json.dumps(stored)


@pytest.mark.parametrize(
    "report",
    [
        {"sandbox_tier": "gvisor"},
        {"provided": True},
        {"model": "m" * 201},
        {"model": ""},
        {"isolation": "a\x00b"},
        {"tool_calls": ["t"] * 1_001},
        {"tool_calls": [{"tool": "edit_file", "arguments": {}}]},
    ],
)
def test_a_report_scf_does_not_know_is_refused(api: Api, db: Any, report: dict[str, Any]) -> None:
    run, _, token = api.leased()
    body = {"status": "succeeded", "attestation": report}
    assert api.post(run, "result", token, body).status_code == 422
    assert _run(db, run).status is RunStatus.RUNNING


def test_a_bundle_needs_a_repository_target(api: Api, db: Any) -> None:
    run, _, token = api.leased()
    body = {"status": "succeeded", "bundle": _encoded(b"PACK")}
    assert api.post(run, "result", token, body).status_code == 422
    assert _run(db, run).status is RunStatus.RUNNING


def test_the_result_body_is_bounded_before_it_is_read() -> None:
    settings = Settings(runner_protocol_enabled=True, runner_bundle_max_bytes=100)
    client = TestClient(create_app(settings))
    body = b"x" * (settings.max_body_bytes + 200)
    path = f"/runner/runs/{uuid.uuid4()}/result"
    assert client.post(path, content=body).status_code == 413


# --- criterion 8: the token ---------------------------------------------------- #


def test_the_token_opens_only_its_own_runs_routes(api: Api, db: Any) -> None:
    run, _, token = api.leased()
    other, _, _ = api.leased()
    own = {f"/runner/runs/{{run_id}}/{what}" for what in ("renew", "events", "result")}
    headers = {"Authorization": f"Bearer {token}"}
    accepted = []
    for method, path, needs in routes(api.http.app):
        if path in own:
            target = path.replace("{run_id}", str(other))
            body = {"events": [MESSAGE]} if path.endswith("events") else {"status": "failed"}
            resp = api.http.request(method, target, headers=headers, json=body)
        elif needs is None:
            continue  # public, or authorised by its own means
        else:
            resp = api.http.request(method, url(path), headers=headers)
        if resp.status_code != 401:
            accepted.append(f"{method} {path} -> {resp.status_code}")
    assert accepted == []
    record = api.http.post(f"/agent/runs/{run}/record/events", headers=headers, json=MESSAGE)
    assert record.status_code == 401
    assert _run(db, other).status is RunStatus.RUNNING
    assert api.post(run, "events", token, {"events": [MESSAGE]}).status_code == 204


@pytest.mark.parametrize("bad", ["", "x", "scf_runner_", "scf_runner_zz_abc", "session"])
def test_no_other_credential_opens_them(api: Api, db: Any, bad: str) -> None:
    run, _, token = api.leased()
    if bad == "session":
        bad = bearer(OWNER)["Authorization"].removeprefix("Bearer ")
    for wrong in (bad, token[:-1], token + "x"):
        assert api.post(run, "result", wrong, {"status": "succeeded"}).status_code == 401
    assert _run(db, run).status is RunStatus.RUNNING


@pytest.mark.parametrize("change", [{"is_active": False}, {"role": UserRole.VIEWER}])
def test_the_lease_ends_with_its_owners_access(api: Api, db: Any, change: dict[str, Any]) -> None:
    run, _, token = api.leased()
    with db.factory() as s:
        s.execute(update(User).where(User.id == OWNER).values(**change))
        s.commit()
    assert api.post(run, "events", token, {"events": [MESSAGE]}).status_code == 401
    assert api.post(run, "renew", token).status_code == 401


def test_the_token_is_stored_only_as_a_hash(api: Api, db: Any) -> None:
    run, _, token = api.leased()
    # The random part may hold "_" itself, so split at the first one after the lease id.
    secret = token.removeprefix("scf_runner_").partition("_")[2]
    assert len(secret) == 43
    assert api.post(run, "events", token, {"events": [{**MESSAGE, "summary": token}]})
    with db.factory() as s:
        lease = s.scalars(select(ExternalRun)).one()
        kept = [lease.token_sha256, repr(_run(db, run).output), repr(_run(db, run).inputs)]
    kept += [e.summary + json.dumps(e.payload) for e in _events(db, run)]
    assert not [k for k in kept if secret in (k or "")]


# --- in production, behind a workspace opt-in (#263) ------------------------------ #

ADMIN = uuid.UUID("00000000-0000-0000-0000-00000000b086")
MATE = uuid.UUID("00000000-0000-0000-0000-00000000b087")


@pytest.fixture
def production(api: Api, db: Any) -> Api:
    """The same app, asked as a production environment, with an administrator and a colleague."""
    settings = Settings(runner_protocol_enabled=True).model_copy(
        update={"environment": "production"}
    )
    api.http.app.dependency_overrides[get_settings] = lambda: settings  # type: ignore[attr-defined]
    with db.factory() as s:
        s.add(User(id=ADMIN, workspace_id=WS, email="a@a.test", role=UserRole.ADMIN))
        s.add(User(id=MATE, workspace_id=WS, email="m@a.test", role=UserRole.MEMBER))
        s.commit()
    return api


def _opt(api: Api, *, enabled: bool = True, **body: Any) -> None:
    resp = api.http.put(
        "/runner/opt-in",
        headers=bearer(ADMIN, role=UserRole.ADMIN),
        json={"enabled": enabled, **body},
    )
    assert resp.status_code == 200, resp.text


def _audit(db: Any, action: str) -> list[AuditLog]:
    with db.factory() as s:
        return list(
            s.scalars(
                select(AuditLog)
                .where(AuditLog.action == f"external_runner.{action}")
                .order_by(AuditLog.seq)
            )
        )


def test_the_switch_no_longer_stops_a_production_start() -> None:
    durable = {name: "redis" if "realtime" in name else "db" for name in DURABLE_STORE_BACKENDS}
    settings = Settings(
        environment="production",
        spec_root="/srv/scf/specs",
        runner_protocol_enabled=True,
        **durable,
    )
    assert settings.runner_protocol_enabled


def test_without_an_opt_in_every_runner_route_refuses(production: Api, db: Any) -> None:
    resp = production.http.post(
        "/agent/runs",
        headers=bearer(OWNER),
        json={"objective": "x", "execution_target": "external_runner"},
    )
    assert (resp.status_code, resp.json()["detail"]) == (409, "external_runner_not_allowed")
    with db.factory() as s:
        assert s.scalars(select(AgentRun)).all() == []
    headers = production.token(OWNER, WS, "runs:execute", "runners:register")
    resp = production.http.post("/runner/registrations", headers=headers, json={"name": "x"})
    assert resp.status_code == 403 and "external_runner_not_allowed" in resp.json()["detail"]
    assert production.lease(str(uuid.uuid4())).status_code == 403


def test_a_live_lease_is_refused_once_the_workspace_is_not_opted_in(
    production: Api, db: Any
) -> None:
    _opt(production)
    run, _, token = production.leased()
    with db.factory() as s:  # as if the opt-in went while nothing had ended the lease yet
        s.execute(update(ExternalRunnerOptIn).values(enabled=False))
        s.commit()
    for what, body in (
        ("renew", None),
        ("events", {"events": [MESSAGE]}),
        ("result", {"status": "succeeded"}),
    ):
        assert production.post(run, what, token, body).status_code == 401


def test_the_opt_in_is_an_administrators_and_audited(production: Api, db: Any) -> None:
    admin = bearer(ADMIN, role=UserRole.ADMIN)
    assert production.http.get("/runner/opt-in", headers=admin).json() == {
        "enabled": False,
        "any_runner": False,
    }
    member = production.http.put("/runner/opt-in", headers=bearer(OWNER), json={"enabled": True})
    _, unbound = production.auth.bootstrap_key(workspace_id=WS, name="ci", role=UserRole.ADMIN)
    machine = production.http.put(
        "/runner/opt-in", headers={"Authorization": f"Bearer {unbound}"}, json={"enabled": True}
    )
    assert member.status_code == machine.status_code == 403

    _opt(production)
    _opt(production, enabled=False)
    changes = _audit(db, "opt_in.updated")
    assert [(c.actor_id, c.details["enabled"]) for c in changes] == [(ADMIN, True), (ADMIN, False)]
    assert all(c.created_at for c in changes)


def test_only_the_starters_own_runner_leases_unless_the_opt_in_widens_it(
    production: Api, db: Any
) -> None:
    _opt(production)
    run, theirs = production.start(), production.register(MATE)
    unknown = production.lease(theirs, uuid.uuid4(), MATE)
    refused = production.lease(theirs, run, MATE)
    assert (refused.status_code, refused.json()) == (unknown.status_code, unknown.json())
    assert refused.status_code == 409
    assert production.lease(theirs, None, MATE).status_code == 204

    _opt(production, any_runner=True)
    assert production.lease(theirs, run, MATE).status_code == 200


def test_turning_the_opt_in_off_ends_the_parked_and_leased_runs(production: Api, db: Any) -> None:
    _opt(production)
    leased, runner, token = production.leased()
    parked = production.start()

    _opt(production, enabled=False)

    for run in (leased, parked):
        row = _run(db, run)
        assert row.status is RunStatus.FAILED and row.completed_at
        assert row.output["stop_detail"] == row.output["error"] == "runner opt-in revoked"
    assert _run(db, leased).output["artifacts"]["executed_by"] == f"runner:{runner}"
    assert production.post(leased, "result", token, {"status": "succeeded"}).status_code == 401


def test_the_sweep_ends_a_run_that_came_in_as_the_opt_in_went(production: Api, db: Any) -> None:
    _opt(production)
    run = production.start()
    with db.factory() as s:
        s.execute(update(ExternalRunnerOptIn).values(enabled=False))
        s.commit()
        assert external_runs.end_revoked_runs(s) == 1
        assert external_runs.end_revoked_runs(s) == 0
    assert _run(db, run).status is RunStatus.FAILED


def test_registrations_and_leases_are_audited_without_a_token(production: Api, db: Any) -> None:
    _opt(production)
    run, runner, token = production.leased()
    assert production.lease(runner, run).status_code == 409

    [registered] = _audit(db, "registered")
    [leased] = _audit(db, "leased")
    [refused] = _audit(db, "lease_refused")
    assert (registered.target_id, registered.actor_id) == (uuid.UUID(runner), OWNER)
    for entry in (leased, refused):
        assert (entry.workspace_id, entry.target_id, entry.actor_id) == (WS, run, OWNER)
        assert entry.details["runner_id"] == runner
    assert (leased.result, refused.result) == ("success", "denied")
    with db.factory() as s:
        entries = s.scalars(select(AuditLog)).all()
        assert not any("scf_" in json.dumps(e.details) for e in entries)
        assert token not in str([e.details for e in entries])


def test_a_personal_token_registers_runners_only_when_asked(production: Api) -> None:
    def mint(**body: Any) -> Any:
        return production.http.post(
            "/auth/personal-tokens",
            headers=bearer(OWNER),
            json={"name": "laptop", "surface": "cli", **body},
        )

    assert mint(register_runners=True).status_code == 422
    assert mint(register_runners=True, start_runs=True, decide=True).status_code == 422
    minted = mint(register_runners=True, start_runs=True)
    assert minted.status_code == 201
    assert minted.json()["scopes"] == ["read", "runners:register", "runs:execute"]
