"""API tests for the /world router (world model): happy paths, RBAC, 404s.

Harness mirrors the attestation API tests: SQLite and Postgres (the root
``db_engine``), principal injected via dependency overrides, and the world
service bound to the request session with a fake clock so record times are
deterministic. Ingest injects a fake model client through the
``resolve_world_model_client`` dependency; the 503 test uses the real
resolver with no provider configured.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

import scf_api.auth.service as auth_service_module
from scf_api.auth.apikeys import RUNS_EXECUTE
from scf_api.auth.run_token import RUN_TOKEN_PREFIX
from scf_api.auth.service import AuthService
from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.services.world_service import (
    get_world_service,
    make_world_service,
    resolve_world_model_client,
)
from scf_auth.tokens import encode_session_jwt
from scf_contracts import ModelRequest, ModelResponse, ModelStreamEvent, UserRole
from scf_contracts.auth import SessionClaims
from scf_db.base import Base
from scf_db.models import AuditLog, User, Workspace, WorldExtractionDrop
from scf_world import SourceKind, StatementInput, WorldModelService

WS = uuid.UUID("00000000-0000-0000-0000-00000000bb01")
WS2 = uuid.UUID("00000000-0000-0000-0000-00000000bb02")
MEMBER = uuid.UUID("00000000-0000-0000-0000-00000000bb11")
MEMBER2 = uuid.UUID("00000000-0000-0000-0000-00000000bb12")
AGENT = uuid.UUID("00000000-0000-0000-0000-00000000bb13")
T0 = datetime(2026, 1, 1, tzinfo=UTC)


class FakeClock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def tick(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)  # type: ignore[arg-type]


class FakeModelClient:
    def __init__(self, script: list[str] | None = None) -> None:
        self._script = list(script or [])
        self.requests: list[ModelRequest] = []

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if self._script:
            return ModelResponse(content=self._script.pop(0))
        return ModelResponse(content='{"statements": []}')

    def stream(self, request: ModelRequest) -> Iterator[ModelStreamEvent]:
        yield ModelStreamEvent(type="text", text=self.complete(request).content)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    sf: sessionmaker[Session] = sessionmaker(bind=db_engine, expire_on_commit=False, class_=Session)
    with sf() as session:
        session.add(Workspace(id=WS, name="Acme WS", slug="acme-ws"))
        session.add(Workspace(id=WS2, name="Other WS", slug="other-ws"))
        session.flush()
        for user in (MEMBER, MEMBER2, AGENT):  # who the audit record names
            session.add(User(id=user, workspace_id=WS, email=f"{user}@test.local"))
        session.commit()
    return sf


def _principal(
    role: UserRole = UserRole.MEMBER,
    *,
    user_id: uuid.UUID = MEMBER,
    workspace_id: uuid.UUID = WS,
) -> Principal:
    return Principal(
        user_id=user_id,
        workspace_id=workspace_id,
        role=role,
        email="world@test.local",
        auth_method="session_jwt",
        scopes=["*"],
    )


def _client(
    factory: sessionmaker[Session],
    clock: FakeClock,
    principal: Principal | None,
    *,
    model_client: FakeModelClient | None = None,
) -> TestClient:
    app: FastAPI = create_app()

    def _get_db() -> Iterator[Session]:
        with factory() as session:
            yield session

    def _service(
        session: Session = Depends(_get_db),  # noqa: B008 - test override seam
    ) -> WorldModelService:
        return make_world_service(session, clock=clock)

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_world_service] = _service
    if principal is not None:  # None: the request's own credential authenticates
        app.dependency_overrides[get_current_principal] = lambda: principal
    if model_client is not None:
        app.dependency_overrides[resolve_world_model_client] = lambda: model_client
    return TestClient(app)


def _declare_based_in(client: TestClient) -> None:
    resp = client.post(
        "/world/ontology/relations",
        json={
            "key": "based_in",
            "label": "based in",
            "kind": "state",
            "range_class": "value",
            "functional": True,
        },
    )
    assert resp.status_code == 201, resp.text


def _assert_based(client: TestClient, value: str, valid_from: str | None = "2020") -> dict:
    resp = client.post(
        "/world/facts",
        json={
            "subject": "Acme",
            "phrase": "based in",
            "predicate_key": "based_in",
            "value": value,
            "valid_from": valid_from,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


# --- ontology --------------------------------------------------------------- #


def test_ontology_create_list_and_validation(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    resp = client.post("/world/ontology/classes", json={"key": "org", "label": "Organisation"})
    assert resp.status_code == 201, resp.text
    assert resp.json()["key"] == "org"

    resp = client.post("/world/ontology/classes", json={"key": "BadKey", "label": "Nope"})
    assert resp.status_code == 422

    resp = client.post("/world/ontology/classes", json={"key": "org", "label": "Again"})
    assert resp.status_code == 409

    _declare_based_in(client)
    relations = client.get("/world/ontology/relations").json()["items"]
    keys = {item["key"] for item in relations}
    assert {"based_in", "known_as"} <= keys  # system relation included

    classes = client.get("/world/ontology/classes").json()["items"]
    assert [item["key"] for item in classes] == ["org"]


def test_viewer_cannot_write(factory, clock) -> None:
    viewer = _client(factory, clock, _principal(UserRole.VIEWER))
    resp = viewer.post("/world/ontology/classes", json={"key": "org", "label": "Organisation"})
    assert resp.status_code == 403
    resp = viewer.post("/world/facts", json={"subject": "Acme", "phrase": "sells", "value": "x"})
    assert resp.status_code == 403
    assert viewer.get("/world/facts").status_code == 200


# --- facts: assert / dedup / two clocks / supersede / retract --------------- #


def test_assert_dedup_and_bitemporal_reads(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    _declare_based_in(client)

    first = _assert_based(client, "Berlin")
    assert first["created"] is True
    # The world clock alone: before Berlin's 2020 start nothing holds.
    before = client.get(
        "/world/facts", params={"predicate": "based_in", "at": "2019-01-01T00:00:00Z"}
    ).json()["items"]
    assert before == []
    again = _assert_based(client, "Berlin")
    assert again["created"] is False
    assert again["id"] == first["id"]

    clock.tick(days=1)
    resp = client.post(
        f"/world/facts/{first['id']}/supersede",
        json={
            "subject": "Acme",
            "phrase": "based in",
            "predicate_key": "based_in",
            "value": "Munich",
            "valid_from": "2020",
        },
    )
    assert resp.status_code == 201, resp.text

    old = client.get(
        "/world/facts",
        params={
            "predicate": "based_in",
            "at": "2021-01-01T00:00:00Z",
            "as_of": first["recorded_at"],
        },
    ).json()["items"]
    assert [item["value"] for item in old] == ["Berlin"]

    now = client.get(
        "/world/facts",
        params={"predicate": "based_in", "at": "2021-01-01T00:00:00Z"},
    ).json()["items"]
    assert [item["value"] for item in now] == ["Munich"]


def test_assert_unknown_relation_and_retract_conflict(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    resp = client.post(
        "/world/facts",
        json={
            "subject": "Acme",
            "phrase": "haunts",
            "predicate_key": "haunts",
            "value": "Berlin",
        },
    )
    assert resp.status_code == 422

    _declare_based_in(client)
    fact = _assert_based(client, "Berlin")
    resp = client.post(f"/world/facts/{fact['id']}/retract", json={"reason": "not_true"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["invalidated_reason"] == "retracted"
    resp = client.post(f"/world/facts/{fact['id']}/retract", json={"reason": "not_true"})
    assert resp.status_code == 409  # already invalidated


def test_cross_workspace_ids_are_404(factory, clock) -> None:
    owner = _client(factory, clock, _principal())
    _declare_based_in(owner)
    fact = _assert_based(owner, "Berlin")

    foreign = _client(factory, clock, _principal(workspace_id=WS2))
    assert foreign.get(f"/world/entities/{fact['subject_id']}").status_code == 404
    assert (
        foreign.post(f"/world/facts/{fact['id']}/retract", json={"reason": "not_true"}).status_code
        == 404
    )
    assert foreign.get("/world/facts").json()["items"] == []


def test_audit_event_emitted_per_mutation(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    resp = client.post("/world/ontology/classes", json={"key": "person", "label": "Person"})
    assert resp.status_code == 201, resp.text
    resp = client.post("/world/ontology/classes", json={"key": "org", "label": "Organisation"})
    assert resp.status_code == 201, resp.text
    _declare_based_in(client)
    fact = _assert_based(client, "Berlin")
    resp = client.post(
        "/world/ontology/relations",
        json={"key": "works_at", "label": "works at", "kind": "state"},
    )
    assert resp.status_code == 201, resp.text
    resp = client.post(
        "/world/facts",
        json={
            "subject": "Ada",
            "subject_type": "person",
            "phrase": "works at",
            "predicate_key": "works_at",
            "object": "Globex",
            "object_type": "org",
        },
    )
    assert resp.status_code == 201, resp.text
    works = resp.json()

    with factory() as session:
        actions = list(
            session.scalars(select(AuditLog.action).where(AuditLog.workspace_id == WS)).all()
        )
    assert "world.fact_asserted" in actions
    assert "world.relation_created" in actions
    with factory() as session:
        rows = list(
            session.scalars(select(AuditLog).where(AuditLog.action == "world.fact_asserted"))
        )
        by_target = {str(row.target_id): row for row in rows}
        assert by_target[fact["id"]].target_id == uuid.UUID(fact["id"])
        # Entity creation/typing side effects are audited on the same
        # event, with the object id (minor 14).
        details = by_target[works["id"]].details
        assert details["object_id"] == works["object_id"]
        assert set(details["created_entity_ids"]) == {
            works["subject_id"],
            works["object_id"],
        }
        assert set(details["typed_entity_ids"]) == {works["subject_id"], works["object_id"]}


# --- run-lessons setting (#400) ---------------------------------------------- #


def test_run_lessons_setting_is_off_admin_only_and_audited(factory, clock) -> None:
    member = _client(factory, clock, _principal())
    assert member.get("/world/settings/run-lessons").json() == {"enabled": False}
    resp = member.put("/world/settings/run-lessons", json={"enabled": True})
    assert resp.status_code == 403, resp.text

    admin = _client(factory, clock, _principal(UserRole.ADMIN))
    assert admin.put("/world/settings/run-lessons", json={"bogus": 1}).status_code == 422
    resp = admin.put("/world/settings/run-lessons", json={"enabled": True})
    assert resp.status_code == 200, resp.text
    assert member.get("/world/settings/run-lessons").json() == {"enabled": True}
    with factory() as session:
        workspace = session.get(Workspace, WS)
        assert workspace is not None and workspace.settings["run_lessons"] == {"enabled": True}
        (row,) = session.scalars(
            select(AuditLog).where(AuditLog.action == "world.run_lessons_settings_updated")
        ).all()
        assert row.workspace_id == WS and row.details == {"enabled": True}
    other = _client(factory, clock, _principal(workspace_id=WS2))
    assert other.get("/world/settings/run-lessons").json() == {"enabled": False}


# --- proposals ---------------------------------------------------------------- #


def _propose_based(client: TestClient, **extra: object) -> dict:
    body: dict[str, object] = {
        "subject": "Acme",
        "phrase": "based in",
        "predicate_key": "based_in",
        "value": "Berlin",
        "valid_from": "2020",
        "rationale": "annual report",
    }
    body.update(extra)
    resp = client.post("/world/proposals", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_agent_runner_proposes_but_cannot_decide(factory, clock) -> None:
    member = _client(factory, clock, _principal())
    _declare_based_in(member)
    agent = _client(factory, clock, _principal(UserRole.AGENT_RUNNER, user_id=AGENT))
    proposal = _propose_based(agent, verdict="accept", gate_confidence=0.9)
    assert proposal["status"] == "proposed"
    assert proposal["gate"]["decision"] == "auto"  # shadow verdict recorded
    assert proposal["proposer_kind"] == "agent"

    # agent-runner lacks WRITE: deciding is 403 at the permission gate.
    resp = agent.post(f"/world/proposals/{proposal['id']}/decision", json={"accept": True})
    assert resp.status_code == 403

    # Isolate the WRITE check from the proposer rule: the member's own
    # proposal must also be refused to the agent, for the WRITE reason,
    # and must remain undecided (M12).
    other = _propose_based(member)
    resp = agent.post(f"/world/proposals/{other['id']}/decision", json={"accept": True})
    assert resp.status_code == 403
    assert "lacks permission 'write'" in resp.json()["detail"]
    listed = member.get("/world/proposals", params={"status": "proposed"}).json()
    assert other["id"] in [item["id"] for item in listed["items"]]

    resp = member.post(f"/world/proposals/{proposal['id']}/decision", json={"accept": True})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["proposal"]["status"] == "accepted"
    assert body["fact"]["proposal_id"] == proposal["id"]
    assert body["fact"]["source_kind"] == "agent"


def test_agent_runner_cannot_claim_person_provenance(factory, clock) -> None:
    member = _client(factory, clock, _principal())
    _declare_based_in(member)
    agent = _client(factory, clock, _principal(UserRole.AGENT_RUNNER, user_id=AGENT))
    proposal = _propose_based(agent, proposer_kind="person")
    assert proposal["proposer_kind"] == "agent"

    resp = member.post(f"/world/proposals/{proposal['id']}/decision", json={"accept": True})
    assert resp.status_code == 200, resp.text
    assert resp.json()["fact"]["source_kind"] == "agent"


def test_member_cannot_decide_own_proposal(factory, clock) -> None:
    proposer = _client(factory, clock, _principal())
    _declare_based_in(proposer)
    proposal = _propose_based(proposer)

    resp = proposer.post(f"/world/proposals/{proposal['id']}/decision", json={"accept": True})
    assert resp.status_code == 403  # decider must not be the proposer

    other = _client(factory, clock, _principal(user_id=MEMBER2))
    resp = other.post(f"/world/proposals/{proposal['id']}/decision", json={"accept": False})
    assert resp.status_code == 422  # rejection needs a reason

    resp = other.post(
        f"/world/proposals/{proposal['id']}/decision",
        json={"accept": False, "reason": "stale"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["proposal"]["status"] == "rejected"

    listed = other.get("/world/proposals", params={"status": "rejected"}).json()
    assert [item["id"] for item in listed["items"]] == [proposal["id"]]


# --- who proposed and who decides (#750): real credentials ---------------------- #

AUTH_SECRET = "world-person-or-agent-secret"


@pytest.fixture
def auth(monkeypatch: pytest.MonkeyPatch) -> AuthService:
    service = AuthService(secret_key=b"7" * 32, auth_secret=AUTH_SECRET)
    monkeypatch.setattr(auth_service_module, "_default_service", service)
    return service


def _jwt(user_id: uuid.UUID = MEMBER, workspace_id: uuid.UUID = WS) -> str:
    now = int(time.time())
    claims = SessionClaims(
        sub=user_id,
        wsid=workspace_id,
        role=UserRole.MEMBER,
        email="ada@acme.test",
        exp=now + 3600,
        iat=now,
    )
    return encode_session_jwt(claims, secret=AUTH_SECRET)


def _key(auth: AuthService, kind: str, workspace_id: uuid.UUID = WS) -> str:
    """One of MEMBER's credentials, or (``unbound``) a key that is nobody's."""
    if kind == "agent":
        return auth.mint_agent_token(workspace_id=workspace_id, name="run", user_id=MEMBER)[1]
    return auth.api_keys.mint(
        workspace_id=workspace_id,
        name=kind,
        role=UserRole.MEMBER,
        user_id=None if kind == "unbound" else MEMBER,
        scopes=["read", RUNS_EXECUTE] if kind == "start-runs" else None,
        surface={"web-session": "web", "start-runs": "cli"}.get(kind),
    )[1]


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _suggest(client: TestClient, token: str) -> dict:
    body = {"subject": "Acme", "phrase": "based in", "value": "Berlin"}
    resp = client.post("/world/proposals", json=body, headers=_bearer(token))
    assert resp.status_code == 201, resp.text
    return resp.json()


def _decide(client: TestClient, proposal: dict, token: str):
    return client.post(
        f"/world/proposals/{proposal['id']}/decision", json={"accept": True}, headers=_bearer(token)
    )


def _add_member(
    factory: sessionmaker[Session], user_id: uuid.UUID = MEMBER, workspace_id: uuid.UUID = WS
) -> None:
    with factory() as session:
        session.merge(
            User(id=user_id, workspace_id=workspace_id, email="ada@acme.test", name="Ada Lovelace")
        )
        session.commit()


@pytest.mark.parametrize("kind", ["unbound", "person-bound", "start-runs", "agent"])
def test_no_key_and_no_agent_decides(factory, clock, auth, kind: str) -> None:
    _add_member(factory)
    client = _client(factory, clock, None)
    proposal = _suggest(client, _jwt(MEMBER2))

    resp = _decide(client, proposal, _key(auth, kind))

    assert resp.status_code == 403
    listed = client.get("/world/proposals", headers=_bearer(_jwt())).json()["items"]
    assert [item["status"] for item in listed] == ["proposed"]


@pytest.mark.parametrize("kind", ["unbound", "person-bound", "start-runs", "agent"])
def test_no_key_and_no_agent_puts_the_model_right(factory, clock, auth, kind: str) -> None:
    _add_member(factory)
    client = _client(factory, clock, None)
    some = uuid.uuid4()
    for method, path, body in (
        ("PATCH", f"/world/entities/{some}", {"label": "x"}),
        ("POST", f"/world/facts/{some}/supersede", {"phrase": "x"}),
        ("POST", f"/world/facts/{some}/retract", {"reason": "other"}),
        ("POST", "/world/merges", {"survivor_id": str(some), "merged_id": str(some)}),
        ("POST", f"/world/merges/{some}/revert", {}),
    ):
        resp = client.request(method, path, json=body, headers=_bearer(_key(auth, kind)))
        assert resp.status_code == 403, f"{method} {path}: {resp.text}"


def test_a_runs_own_token_decides_nothing(factory, clock, auth) -> None:
    client = _client(factory, clock, None)
    proposal = _suggest(client, _jwt(MEMBER2))
    assert _decide(client, proposal, f"{RUN_TOKEN_PREFIX}anything").status_code == 401


def test_a_signed_in_person_decides_anothers_suggestion(factory, clock, auth) -> None:
    client = _client(factory, clock, None)
    proposal = _suggest(client, _jwt(MEMBER2))
    resp = _decide(client, proposal, _jwt())
    assert resp.status_code == 200, resp.text
    assert resp.json()["proposal"]["decided_by"] == str(MEMBER)


def test_the_session_a_browser_sign_in_sets_decides(factory, clock, auth) -> None:
    # OIDC, SAML and the sign-in link all put a key on the ``web`` surface in the cookie.
    client = _client(factory, clock, None)
    proposal = _suggest(client, _jwt(MEMBER2))
    client.cookies.set("forge_session", _key(auth, "web-session"))
    resp = client.post(
        f"/world/proposals/{proposal['id']}/decision",
        json={"accept": True},
        headers={"Sec-Fetch-Site": "same-origin"},
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize("filed_with", ["session", "web-session", "person-bound"])
def test_a_person_never_decides_their_own_whichever_credential_filed_it(
    factory, clock, auth, filed_with: str
) -> None:
    client = _client(factory, clock, None)
    token = _jwt() if filed_with == "session" else _key(auth, filed_with)
    proposal = _suggest(client, token)
    assert proposal["proposer_kind"] == "person"
    for session in (_jwt(), _key(auth, "web-session")):
        resp = _decide(client, proposal, session)
        assert resp.status_code == 403
        assert "their own" in resp.json()["detail"]


@pytest.mark.parametrize("kind", ["start-runs", "agent"])
def test_a_person_decides_what_their_agent_suggested(factory, clock, auth, kind: str) -> None:
    _add_member(factory)
    client = _client(factory, clock, None)
    proposal = _suggest(client, _key(auth, kind))
    assert proposal["proposer_kind"] == "agent"
    assert proposal["proposer"] == str(MEMBER)  # the person it worked for
    assert proposal["proposer_name"] == "Ada Lovelace"

    resp = _decide(client, proposal, _jwt())
    assert resp.status_code == 200, resp.text
    assert resp.json()["fact"]["source_kind"] == "agent"


def test_a_key_bound_to_nobody_suggests_nothing(factory, clock, auth) -> None:
    client = _client(factory, clock, None)
    resp = client.post(
        "/world/proposals",
        json={"subject": "Acme", "phrase": "based in", "value": "Berlin"},
        headers=_bearer(_key(auth, "unbound")),
    )
    assert resp.status_code == 403
    assert "bound to a person" in resp.json()["detail"]


def test_an_earlier_suggestion_over_mcp_keeps_the_rule_it_was_made_under(
    factory, clock, auth
) -> None:
    # ``mcp`` was recorded for a person and for their agent alike.
    with factory() as session:
        proposal = make_world_service(session, clock=clock).create_proposal(
            WS,
            StatementInput(phrase="based in", subject_name="Acme", value="Berlin"),
            proposer_kind=SourceKind.MCP,
            proposer=str(MEMBER),
        )
        session.commit()
    client = _client(factory, clock, None)
    assert _decide(client, {"id": proposal.id}, _jwt()).status_code == 403
    assert _decide(client, {"id": proposal.id}, _jwt(MEMBER2)).status_code == 200


def test_a_decision_and_its_audit_entry_name_the_person_on_postgres(
    pg_engine: Engine, clock, auth
) -> None:
    Base.metadata.create_all(pg_engine)
    factory = sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)
    ws, user = uuid.uuid4(), uuid.uuid4()
    with factory() as session:
        session.add(Workspace(id=ws, name="PG", slug=f"pg-{ws.hex[:8]}"))
        session.commit()
    _add_member(factory, user, ws)
    client = _client(factory, clock, None)
    agent = auth.mint_agent_token(workspace_id=ws, name="run", user_id=user)[1]
    resp = _decide(client, _suggest(client, agent), _jwt(user, ws))
    assert resp.status_code == 200, resp.text

    [stored] = client.get("/world/proposals", headers=_bearer(_jwt(user, ws))).json()["items"]
    assert (stored["decided_by"], stored["decided_by_name"]) == (str(user), "Ada Lovelace")
    with factory() as session:
        entry = session.scalars(
            select(AuditLog).where(
                AuditLog.workspace_id == ws, AuditLog.action == "world.proposal_decided"
            )
        ).one()
    assert (entry.actor_id, entry.actor_type) == (user, "user")
    assert entry.details["decider_kind"] == "person"
    assert (entry.details["proposer_kind"], entry.details["proposer"]) == ("agent", str(user))


# --- merges, derive, conflicts ------------------------------------------------- #


def test_merges_via_api(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    a = client.post(
        "/world/facts", json={"subject": "Acme Inc", "phrase": "sells", "value": "w"}
    ).json()
    b = client.post(
        "/world/facts",
        json={"subject": "Acme Subsidiary", "phrase": "sells", "value": "g"},
    ).json()

    resp = client.post(
        "/world/merges",
        json={"survivor_id": a["subject_id"], "merged_id": a["subject_id"]},
    )
    assert resp.status_code == 409

    resp = client.post(
        "/world/merges",
        json={
            "survivor_id": a["subject_id"],
            "merged_id": b["subject_id"],
            "reason": "same company",
        },
    )
    assert resp.status_code == 201, resp.text
    merge_id = resp.json()["id"]

    profile = client.get(f"/world/entities/{b['subject_id']}").json()
    assert profile["resolved_id"] == a["subject_id"]

    resp = client.post(f"/world/merges/{merge_id}/revert", json={"reason": "oops"})
    assert resp.status_code == 200, resp.text
    profile = client.get(f"/world/entities/{b['subject_id']}").json()
    assert profile["resolved_id"] == b["subject_id"]

    clock.tick(days=1)
    other = _client(factory, clock, _principal(user_id=MEMBER2))
    resp = other.post(
        "/world/merges",
        json={"survivor_id": b["subject_id"], "merged_id": a["subject_id"], "reason": "again"},
    )
    assert resp.status_code == 201, resp.text
    first = client.get("/world/merges", params={"limit": 1}).json()
    [live] = first["items"]
    assert (live["survivor_label"], live["merged_label"]) == ("Acme Subsidiary", "Acme Inc")
    assert (live["actor_name"], live["reason"]) == (f"{MEMBER2}@test.local", "again")
    assert live["reverted_at"] is None
    rest = client.get("/world/merges", params={"offset": first["next_cursor"]}).json()
    [undone] = rest["items"]
    assert (undone["id"], undone["reason"]) == (merge_id, "same company")
    assert undone["actor_name"] == undone["reverted_by_name"] == f"{MEMBER}@test.local"
    assert (undone["revert_reason"], rest["next_cursor"]) == ("oops", None)

    foreign = _client(factory, clock, _principal(workspace_id=WS2))
    assert foreign.get("/world/merges").json() == {"items": [], "next_cursor": None}


def test_a_person_renames_a_thing_and_changes_its_kind(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    for key in ("firm", "person"):
        client.post("/world/ontology/classes", json={"key": key, "label": key.title()})
    thing = client.post(
        "/world/facts",
        json={"subject": "Acme", "subject_type": "firm", "phrase": "sells", "value": "w"},
    ).json()["subject_id"]
    before = clock().isoformat()
    clock.tick(days=1)

    resp = client.patch(
        f"/world/entities/{thing}", json={"label": " Globex ", "type_key": "person"}
    )
    assert resp.status_code == 200, resp.text
    changed = resp.json()
    assert (changed["label"], changed["type_key"], changed["type_source"]) == (
        "Globex",
        "person",
        "person",
    )

    for name in ("acme", "globex"):
        [found] = client.get("/world/entities", params={"q": name}).json()["items"]
        assert (found["id"], found["label"]) == (thing, "Globex")
    then = client.get(f"/world/entities/{thing}", params={"as_of": before}).json()["entity"]
    assert (then["label"], then["type_key"]) == ("Acme", "firm")
    with factory() as session:
        [entry] = session.scalars(
            select(AuditLog).where(AuditLog.action == "world.entity_changed")
        ).all()
    assert (entry.actor_id, entry.target_id) == (MEMBER, uuid.UUID(thing))
    assert entry.details == {
        "old": {"label": "Acme", "type_key": "firm"},
        "new": {"label": "Globex", "type_key": "person"},
    }

    for body, status_code in (({"label": " "}, 422), ({"type_key": "nothing"}, 422), ({}, 200)):
        assert client.patch(f"/world/entities/{thing}", json=body).status_code == status_code
    foreign = _client(factory, clock, _principal(workspace_id=WS2))
    assert foreign.patch(f"/world/entities/{thing}", json={"label": "x"}).status_code == 404


def test_why_a_fact_was_withdrawn_is_in_the_audit_record(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    fact = client.post(
        "/world/facts", json={"subject": "Acme", "phrase": "sells", "value": "w"}
    ).json()
    path = f"/world/facts/{fact['id']}/retract"
    assert client.post(path).status_code == 422
    assert client.post(path, json={"reason": "because it is"}).status_code == 422
    assert client.post(path, json={"reason": "repeated"}).status_code == 200
    with factory() as session:
        [entry] = session.scalars(
            select(AuditLog).where(AuditLog.action == "world.fact_retracted")
        ).all()
    assert entry.details["reason"] == "repeated"


def test_derive_and_conflicts_endpoints(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    resp = client.post(
        "/world/ontology/relations",
        json={"key": "part_of", "label": "part of", "kind": "state", "transitive": True},
    )
    assert resp.status_code == 201, resp.text
    for subject, target in (("Alpha", "Beta"), ("Beta", "Gamma")):
        resp = client.post(
            "/world/facts",
            json={
                "subject": subject,
                "phrase": "part of",
                "predicate_key": "part_of",
                "object": target,
            },
        )
        assert resp.status_code == 201, resp.text

    first = client.post("/world/derive").json()
    assert first["created"] == 1  # Alpha part_of Gamma
    second = client.post("/world/derive").json()
    assert second["created"] == 0 and second["invalidated"] == 0

    # Two overlapping explicit Berlin/Munich values conflict.
    _declare_based_in(client)
    client.post(
        "/world/facts",
        json={
            "subject": "Acme",
            "phrase": "based in",
            "predicate_key": "based_in",
            "value": "Berlin",
            "valid_from": "2020",
            "valid_to": "2025",
        },
    )
    client.post(
        "/world/facts",
        json={
            "subject": "Acme",
            "phrase": "based in",
            "predicate_key": "based_in",
            "value": "Munich",
            "valid_from": "2023",
        },
    )
    conflicts = client.get("/world/conflicts", params={"at": "2024-01-01T00:00:00Z"}).json()[
        "items"
    ]
    [overlap] = [item for item in conflicts if item["kind"] == "functional_overlap"]
    assert {fact["text"] for fact in overlap["facts"]} == {
        "Acme based in Berlin",
        "Acme based in Munich",
    }
    assert [fact["fact_id"] for fact in overlap["facts"]] == overlap["fact_ids"]
    assert {fact["subject_id"] for fact in overlap["facts"]} == {overlap["subject_id"]}


# --- decisions ------------------------------------------------------------------- #


def test_decisions_and_drift_via_api(factory, clock) -> None:
    client = _client(factory, clock, _principal())

    def _sell(subject: str, value: str) -> dict:
        resp = client.post(
            "/world/facts",
            json={"subject": subject, "phrase": "sells", "value": value, "valid_from": "2020"},
        )
        assert resp.status_code == 201, resp.text
        return resp.json()

    fact_a = _sell("Acme", "widgets")
    fact_b = _sell("Globex", "gadgets")

    resp = client.post(
        "/world/decisions",
        json={
            "title": "Supplier pick",
            "outcome": "both approved",
            "fact_ids": [fact_a["id"], fact_b["id"]],
            "links": {"spec_key": "SPEC-1"},
        },
    )
    assert resp.status_code == 201, resp.text
    decision = resp.json()

    drift = client.get(f"/world/decisions/{decision['id']}/drift").json()
    assert drift["drifted"] is False

    resp = client.post(
        f"/world/facts/{fact_a['id']}/supersede",
        json={
            "subject": "Acme",
            "phrase": "sells",
            "value": "sprockets",
            "valid_from": "2020",
        },
    )
    assert resp.status_code == 201, resp.text
    successor_id = resp.json()["id"]

    drift = client.get(f"/world/decisions/{decision['id']}/drift").json()
    assert drift["drifted"] is True
    item = [entry for entry in drift["items"] if entry["status"] == "superseded"]
    assert len(item) == 1
    assert item[0]["superseded_by"] == successor_id

    foreign = _client(factory, clock, _principal(workspace_id=WS2))
    assert foreign.get(f"/world/decisions/{decision['id']}").status_code == 404


# --- entities: search and changes ----------------------------------------------- #


def test_entity_search_and_changes(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    _declare_based_in(client)
    fact = _assert_based(client, "Berlin")

    found = client.get("/world/entities", params={"q": "acm"}).json()["items"]
    assert len(found) == 1
    entity_id = found[0]["id"]

    clock.tick(days=1)
    resp = client.post(f"/world/facts/{fact['id']}/retract", json={"reason": "not_true"})
    assert resp.status_code == 200

    changes = client.get(f"/world/entities/{entity_id}/changes").json()["items"]
    kinds = [
        (entry["kind"], entry["reason"]) for entry in changes if entry["fact_id"] == fact["id"]
    ]
    assert kinds == [("invalidated", "retracted"), ("asserted", None)]


# --- ingest ----------------------------------------------------------------------- #


def test_ingest_503_without_model(factory, clock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCF_MODEL_PROVIDER", raising=False)
    client = _client(factory, clock, _principal())  # real resolver, no provider
    resp = client.post(
        "/world/ingest",
        json={"source_ref": "doc.md", "title": "Doc", "text": "Acme exists."},
    )
    assert resp.status_code == 503
    assert "provider" in resp.json()["detail"]


def test_ingest_with_fake_model(factory, clock) -> None:
    text = "Acme moved to Berlin in 2020."
    reply = json.dumps(
        {
            "statements": [
                {
                    "quote": "Acme moved to Berlin in 2020",
                    "subject": "Acme",
                    "subject_kind": "named",
                    "phrase": "moved to",
                    "object": None,
                    "value": "Berlin",
                    "object_kind": "value",
                    "time": {"from": "2020", "to": None, "words": "in 2020"},
                    "mood": None,
                    "qualifiers": {"role": "tenant"},
                },
                {
                    "quote": "Acme moved to London",
                    "subject": "Acme",
                    "subject_kind": "named",
                    "phrase": "moved to",
                    "object": None,
                    "value": "London",
                    "object_kind": "value",
                    "time": None,
                    "mood": None,
                    "qualifiers": {},
                },
            ]
        }
    )
    fake = FakeModelClient([reply])
    client = _client(factory, clock, _principal(), model_client=fake)
    resp = client.post("/world/ingest", json={"source_ref": "doc.md", "title": "Doc", "text": text})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["facts_created"] == 1
    assert body["drops_by_reason"] == {"quote_not_in_chunk": 1}
    assert fake.requests[0].temperature == 0.0

    # Ingest runs on the real clock (production path); read with a wide as_of.
    facts = client.get("/world/facts", params={"as_of": "2999-01-01T00:00:00Z"}).json()["items"]
    moved = [item for item in facts if item["phrase"] == "moved to"]
    assert len(moved) == 1
    assert moved[0]["evidence"][0]["quote"] == "Acme moved to Berlin in 2020"
    assert moved[0]["qualifiers"] == {"role": "tenant"}

    [drop] = client.get("/world/drops").json()["items"]
    assert drop["source_ref"] == "doc.md"
    assert drop["reason"] == "quote_not_in_chunk"
    assert drop["text"] == "Acme moved to London"
    assert drop["statement"] == "Acme moved to London"


def test_drops_page_newest_first_and_stay_in_their_workspace(factory, clock) -> None:
    with factory() as session:
        for number in range(3):
            session.add(
                WorldExtractionDrop(
                    workspace_id=WS,
                    source_ref=f"doc{number}.md",
                    chunk_index=0,
                    reason="malformed_item",
                    item={"item": f"item {number}"} if number else None,
                    created_at=clock.now + timedelta(minutes=number),
                )
            )
        session.commit()
    client = _client(factory, clock, _principal())
    first = client.get("/world/drops", params={"limit": 2}).json()
    assert [drop["source_ref"] for drop in first["items"]] == ["doc2.md", "doc1.md"]
    assert first["items"][0]["text"] == "item 2"
    assert first["items"][0]["statement"] is None
    rest = client.get("/world/drops", params={"offset": first["next_cursor"]}).json()
    assert [(drop["source_ref"], drop["text"]) for drop in rest["items"]] == [("doc0.md", "")]
    assert rest["next_cursor"] is None

    theirs = _client(factory, clock, _principal(workspace_id=WS2))
    assert theirs.get("/world/drops").json() == {"items": [], "next_cursor": None}


def test_ingest_refuses_an_oversized_document_before_any_model_call(factory, clock) -> None:
    from scf_world.service import MAX_INGEST_CHARS

    fake = FakeModelClient([])
    client = _client(factory, clock, _principal(), model_client=fake)
    resp = client.post(
        "/world/ingest",
        json={"source_ref": "big.md", "title": "Big", "text": "a" * (MAX_INGEST_CHARS + 1)},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "text"]
    assert fake.requests == []


# --- fact feedback (GET /world/facts/{id}/feedback) -------------------------- #


def _fact_with_feedback(factory, clock, outcomes: list[str]) -> tuple[str, list[uuid.UUID]]:
    from scf_db.models import AgentRun, WorldFactFeedback

    owner = _client(factory, clock, _principal())
    _declare_based_in(owner)
    fact_id = _assert_based(owner, "Berlin")["id"]
    runs: list[uuid.UUID] = []
    with factory() as session:
        for outcome in outcomes:
            run = AgentRun(workspace_id=WS)
            session.add(run)
            session.flush()
            runs.append(run.id)
            # One shared timestamp: only the row-id tie-break orders them.
            session.add(
                WorldFactFeedback(
                    workspace_id=WS,
                    fact_id=uuid.UUID(fact_id),
                    run_id=run.id,
                    outcome=outcome,
                    created_at=T0,
                    updated_at=T0,
                )
            )
        session.commit()
    return fact_id, runs


def test_fact_feedback_returns_rows_in_recorded_order(factory, clock) -> None:
    fact_id, runs = _fact_with_feedback(factory, clock, ["reinforced", "weakened"])
    client = _client(factory, clock, _principal(UserRole.VIEWER))
    resp = client.get(f"/world/facts/{fact_id}/feedback")
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert {(i["run_id"], i["outcome"]) for i in items} == {
        (str(runs[0]), "reinforced"),
        (str(runs[1]), "weakened"),
    }
    assert all(set(i) == {"run_id", "outcome"} for i in items)
    # Same created_at on both rows: the order must follow the row id.
    with factory() as session:
        from scf_db.models import WorldFactFeedback

        ids = list(session.scalars(select(WorldFactFeedback.run_id).order_by(WorldFactFeedback.id)))
    assert [i["run_id"] for i in items] == [str(r) for r in ids]
    # Feedback on another fact must not leak into this fact's list.
    other = _assert_based(_client(factory, clock, _principal()), "Paris")["id"]
    assert other != fact_id
    with factory() as session:
        from scf_db.models import AgentRun, WorldFactFeedback

        stray = AgentRun(workspace_id=WS)
        session.add(stray)
        session.flush()
        session.add(
            WorldFactFeedback(
                workspace_id=WS,
                fact_id=uuid.UUID(other),
                run_id=stray.id,
                outcome="weakened",
                created_at=T0,
                updated_at=T0,
            )
        )
        session.commit()
    again = client.get(f"/world/facts/{fact_id}/feedback").json()["items"]
    assert str(stray.id) not in [i["run_id"] for i in again]
    assert [i["run_id"] for i in again] == [i["run_id"] for i in items]
    # Paging walks the same order.
    page = client.get(f"/world/facts/{fact_id}/feedback", params={"limit": 1, "offset": 1})
    assert [i["run_id"] for i in page.json()["items"]] == [str(ids[1])]


def test_fact_feedback_empty_for_fact_without_rows(factory, clock) -> None:
    fact_id, _ = _fact_with_feedback(factory, clock, [])
    client = _client(factory, clock, _principal(UserRole.VIEWER))
    resp = client.get(f"/world/facts/{fact_id}/feedback")
    assert resp.status_code == 200
    assert resp.json() == {"items": []}


def test_fact_feedback_unknown_fact_is_404(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    assert client.get(f"/world/facts/{uuid.uuid4()}/feedback").status_code == 404
    fact_id, _ = _fact_with_feedback(factory, clock, ["reinforced"])
    # The route exists for the owner, so the 404s above and below are not a missing route.
    assert client.get(f"/world/facts/{fact_id}/feedback").status_code == 200
    foreign = _client(factory, clock, _principal(workspace_id=WS2))
    assert foreign.get(f"/world/facts/{fact_id}/feedback").status_code == 404


def test_fact_feedback_requires_authentication(factory, clock) -> None:
    fact_id, _ = _fact_with_feedback(factory, clock, ["reinforced"])
    app = create_app()

    def _get_db() -> Iterator[Session]:
        with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db
    anon = TestClient(app)
    assert anon.get("/world/facts").status_code == 401
    assert anon.get(f"/world/facts/{fact_id}/feedback").status_code == 401


def test_fact_feedback_offset_beyond_integer_range_is_422(factory, clock) -> None:
    fact_id, _ = _fact_with_feedback(factory, clock, ["reinforced"])
    client = _client(factory, clock, _principal(UserRole.VIEWER))
    too_big = client.get(f"/world/facts/{fact_id}/feedback", params={"offset": 2**63})
    assert too_big.status_code == 422
    assert client.get(f"/world/facts/{fact_id}/feedback", params={"offset": 2**31 - 1}).json() == {
        "items": []
    }


_LIST_ROUTES = ["/world/entities", "/world/facts", "/world/proposals"]


@pytest.mark.parametrize("path", _LIST_ROUTES)
def test_list_offset_beyond_integer_range_is_422(factory, clock, path: str) -> None:
    client = _client(factory, clock, _principal(UserRole.VIEWER))
    assert client.get(path, params={"offset": 2**63}).status_code == 422


@pytest.mark.parametrize("path", _LIST_ROUTES)
def test_list_offset_zero_still_answers(factory, clock, path: str) -> None:
    client = _client(factory, clock, _principal())
    _declare_based_in(client)
    _assert_based(client, "Berlin")
    _propose_based(client, value="Paris")
    resp = client.get(path, params={"offset": 0, "limit": 50})
    assert resp.status_code == 200
    assert resp.json()["items"]
