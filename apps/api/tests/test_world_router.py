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
import threading
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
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
from scf_api.routers import knowledge as knowledge_router
from scf_api.routers import world_vocabulary, world_work
from scf_api.routers.knowledge import get_knowledge_service
from scf_api.routers.observability import get_observability_analytics_service
from scf_api.routers.world import get_export_session_factory
from scf_api.services.observability_analytics_service import build_analytics_service
from scf_api.services.world_service import (
    get_world_service,
    make_world_service,
    resolve_world_model_client,
)
from scf_auth.tokens import encode_session_jwt
from scf_contracts import ModelRequest, ModelResponse, ModelStreamEvent, UserRole
from scf_contracts.auth import SessionClaims
from scf_contracts.dtos import Chunk
from scf_db.base import Base
from scf_db.models import (
    AuditLog,
    KnowledgeSource,
    KnowledgeSyncRun,
    RetrievalChunk,
    User,
    Workspace,
    WorldExtractionDrop,
    WorldOpinion,
)
from scf_db.models.enums import RunStatus
from scf_db.models.world import WorldCheck, WorldDocument, WorldJob, WorldProposal
from scf_knowledge import KnowledgeService
from scf_knowledge.stores import PgVectorStore
from scf_mcp.transports.http import HttpMcpTransport
from scf_reader.client import READER_URL_ENV
from scf_reader.server import serve
from scf_world import SourceKind, StatementInput, WorldModelService, WorldRepository
from scf_world import auto_accept as auto_accept_module
from scf_world.checking import Verdict, record_verdicts
from scf_world.documents import document_ref
from scf_world.duplicates import Answer, changed_things, pairs_to_ask, record_answers
from scf_world.linking import suggest_links, words_to_ask
from scf_world.links import LinkAnswer
from scf_world.opinions import Opinion, Question, record_opinion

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
    app.dependency_overrides[get_export_session_factory] = lambda: factory
    app.dependency_overrides[get_observability_analytics_service] = lambda: build_analytics_service(
        factory
    )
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
            select(AuditLog)
            .where(AuditLog.action == "world.run_lessons_settings_updated")
            .order_by(AuditLog.seq)
        ).all()
        assert row.workspace_id == WS and row.details == {"enabled": True}
    other = _client(factory, clock, _principal(workspace_id=WS2))
    assert other.get("/world/settings/run-lessons").json() == {"enabled": False}


# --- links between words and the vocabulary, and their upkeep (#762) ------------ #


def test_upkeep_is_off_until_an_admin_sets_a_limit_and_audited(factory, clock) -> None:
    member = _client(factory, clock, _principal())
    assert member.get("/world/settings/upkeep").json() == {"calls_per_day": 0}
    assert member.put("/world/settings/upkeep", json={"calls_per_day": 5}).status_code == 403

    admin = _client(factory, clock, _principal(UserRole.ADMIN))
    for wrong in ({"calls_per_day": -1}, {"bogus": 1}):
        assert admin.put("/world/settings/upkeep", json=wrong).status_code == 422
    resp = admin.put("/world/settings/upkeep", json={"calls_per_day": 5})
    assert resp.status_code == 200, resp.text
    assert member.get("/world/settings/upkeep").json() == {"calls_per_day": 5}
    with factory() as session:
        [row] = session.scalars(
            select(AuditLog)
            .where(AuditLog.action == "world.upkeep_settings_updated")
            .order_by(AuditLog.seq)
        )
        assert (row.workspace_id, row.details) == (WS, {"calls_per_day": 5})
    other = _client(factory, clock, _principal(workspace_id=WS2))
    assert other.get("/world/settings/upkeep").json() == {"calls_per_day": 0}


def test_a_link_is_accepted_as_something_else_listed_and_undone(factory, clock, auth) -> None:
    client = _client(
        factory,
        clock,
        _principal(),
        model_client=FakeModelClient(
            [
                json.dumps(
                    {
                        "statements": [
                            {
                                "quote": "Acme sits in Berlin",
                                "subject": "Acme",
                                "phrase": "sits in",
                                "value": "Berlin",
                                "object_kind": "value",
                            }
                        ]
                    }
                )
            ]
        ),
    )
    _declare_based_in(client)
    text = {"source_ref": "a.md", "title": "a.md", "text": "Acme sits in Berlin."}
    assert client.post("/world/ingest", json=text).status_code == 200
    with factory() as session:
        world = make_world_service(session, clock=clock)
        [words] = words_to_ask(world, WS, limit=30)
        suggest_links(world, WS, [LinkAnswer(words, "based_in", why="Same.")])
        session.commit()

    people = _client(factory, clock, None)
    me = _bearer(_jwt())
    assert people.get("/world/proposals?kind=fact", headers=me).json()["items"] == []
    queue = "/world/proposals?kind=link&kind=vocabulary&sort=uses&status=proposed"
    [proposal] = people.get(queue, headers=me).json()["items"]
    assert (proposal["uses"], proposal["quotes"]) == (1, ["Acme sits in Berlin"])
    assert people.get(f"{queue}&offset=1", headers=me).json()["items"] == []
    decide = f"/world/proposals/{proposal['id']}/decision"
    refused = people.post(decide, json={"accept": True, "target_key": "nope"}, headers=me)
    assert refused.status_code == 422, refused.text
    resp = people.post(decide, json={"accept": True, "target_key": "based_in"}, headers=me)
    assert resp.status_code == 200, resp.text

    [link] = people.get("/world/links", headers=me).json()["items"]
    assert (link["phrase"], link["target_key"], link["decided_by"]) == (
        "sits in",
        "based_in",
        str(MEMBER),
    )
    [fact] = people.get("/world/facts?predicate=based_in", headers=me).json()["items"]
    assert (fact["phrase"], fact["words"]) == ("based in", ["sits in"])
    assert [quote["quote"] for quote in fact["evidence"]] == ["Acme sits in Berlin"]

    path = f"/world/links/{link['id']}"
    assert people.delete(path, headers=_bearer(_key(auth, "person-bound"))).status_code == 403
    undone = people.delete(path, headers=me)
    assert undone.status_code == 200, undone.text
    assert undone.json()["facts_withdrawn"] == 1
    assert people.delete(path, headers=me).status_code == 404
    # Reading a document takes the time of day, not the test's clock.
    after = people.get("/world/facts?as_of=2100-01-01T00:00:00Z", headers=me).json()["items"]
    phrases = {fact["phrase"] for fact in after}
    assert "sits in" in phrases and "based in" not in phrases
    with factory() as session:
        [row] = session.scalars(select(AuditLog).where(AuditLog.action == "world.link_undone"))
        assert row.details == {"target_key": "based_in", "facts_withdrawn": 1}


def test_a_contradiction_is_dismissed_by_a_person_and_audited(factory, clock, auth) -> None:
    client = _client(factory, clock, _principal())
    body = {"key": "above", "label": "above", "kind": "state", "asymmetric": True}
    made = client.post("/world/ontology/relations", json={**body, "irreflexive": True})
    assert (made.json()["asymmetric"], made.json()["irreflexive"]) == (True, True)
    assert (
        client.post(
            "/world/ontology/relations", json={**body, "key": "x", "symmetric": True}
        ).status_code
        == 422
    )
    for one, other in (("Up", "Down"), ("Down", "Up")):
        said = {"subject": one, "phrase": "above", "predicate_key": "above", "object": other}
        assert client.post("/world/facts", json=said).status_code == 201

    people = _client(factory, clock, None)
    me = _bearer(_jwt())
    [conflict] = people.get("/world/conflicts", headers=me).json()["items"]
    assert conflict["kind"] == "both_ways"
    path = f"/world/conflicts/{conflict['key']}/dismiss"
    assert people.post(path, headers=_bearer(_key(auth, "person-bound"))).status_code == 403
    assert people.post(path, headers=me).status_code == 204
    assert people.get("/world/conflicts", headers=me).json()["items"] == []
    assert people.post(path, headers=me).status_code == 404
    with factory() as session:
        [row] = session.scalars(
            select(AuditLog)
            .where(AuditLog.action == "world.conflict_dismissed")
            .order_by(AuditLog.seq)
        )
        assert row.details == {"kind": "both_ways", "fact_ids": conflict["fact_ids"]}


def _risk(client: TestClient, **more: object) -> dict:
    """A kind and a relation, and a rule for things of that kind with no contract."""
    for path, key in (("classes", "firm"), ("relations", "contract")):
        body = {"key": key, "label": key, **({"kind": "state"} if key == "contract" else {})}
        assert client.post(f"/world/ontology/{path}", json=body).status_code == 201
    for label in ("Acme", "Globex"):
        said = {"subject": label, "subject_type": "firm", "phrase": "is", "value": "big"}
        assert client.post("/world/facts", json=said).status_code == 201
    when = {"conditions": [{"field": "contract", "op": "is_null"}]}
    return {"class": "firm", "when": when, "then": {"label": "at risk"}, **more}


def test_only_people_write_rules_and_each_change_is_on_record(factory, clock, auth) -> None:
    definition = _risk(_client(factory, clock, _principal()))
    people, me = _client(factory, clock, None), _bearer(_jwt())
    rule = {"key": "risk", "name": "Risk", "definition": definition}
    change = {"name": "Risk", "definition": definition, "enabled": True}
    for who in (_key(auth, "person-bound"), _key(auth, "agent"), _jwt(role=UserRole.VIEWER)):
        headers = _bearer(who)
        for reply in (
            people.post("/world/rules", json=rule, headers=headers),
            people.post("/world/rules/preview", json=rule, headers=headers),
            people.put("/world/rules/risk", json=change, headers=headers),
            people.delete("/world/rules/risk", headers=headers),
        ):
            assert reply.status_code == 403, reply.text

    made = people.post("/world/rules", json=rule, headers=me)
    assert (made.status_code, made.json()["enabled"]) == (201, False)
    assert people.post("/world/rules", json=rule, headers=me).status_code == 409
    changed = people.put("/world/rules/risk", json=change, headers=me)
    assert (changed.json()["enabled"], changed.json()["version"]) == (True, 2)
    assert people.get("/world/rules", headers=me).json()["items"] == [changed.json()]
    assert people.delete("/world/rules/risk", headers=me).status_code == 204
    assert people.get("/world/rules/risk/matches", headers=me).status_code == 404
    with factory() as session:
        rows = session.scalars(
            select(AuditLog).where(AuditLog.target_type == "world_rule").order_by(AuditLog.seq)
        )
        assert [(row.action, row.actor_id, row.details) for row in rows] == [
            ("world.rule_created", MEMBER, {"key": "risk", "version": 1, "enabled": False}),
            ("world.rule_updated", MEMBER, {"key": "risk", "version": 2, "enabled": True}),
            ("world.rule_deleted", MEMBER, {"key": "risk", "version": 2, "enabled": True}),
        ]


def test_a_rule_is_seen_before_it_is_kept_and_asked_about_the_past(factory, clock, auth) -> None:
    client = _client(factory, clock, _principal())
    definition = _risk(client)
    people, me = _client(factory, clock, None), _bearer(_jwt())
    seen = people.post("/world/rules/preview", json={"definition": definition}, headers=me).json()
    assert ([item["thing"]["label"] for item in seen["items"]], seen["total"]) == (
        ["Acme", "Globex"],
        2,
    )
    assert people.get("/world/rules", headers=me).json()["items"] == []
    wrong = {**definition, "class": "planet"}
    for path in ("/world/rules/preview", "/world/rules"):
        body = {"key": "risk", "name": "Risk", "definition": wrong}
        refused = people.post(path, json=body, headers=me)
        assert (refused.status_code, refused.json()["detail"]) == (422, "unknown class 'planet'")

    body = {"key": "risk", "name": "Risk", "definition": definition}
    assert people.post("/world/rules", json=body, headers=me).status_code == 201
    signed = {"phrase": "contract", "predicate_key": "contract", "value": "C-1"}
    said = client.post("/world/facts", json={"subject": "Acme", **signed, "valid_from": "2025"})
    assert said.status_code == 201, said.text

    def matched(**query: str) -> list[str]:
        found = people.get("/world/rules/risk/matches", params=query, headers=me)
        return [item["thing"]["label"] for item in found.json()["items"]]

    assert (matched(), matched(at="2024-06-01T00:00:00Z")) == (["Globex"], ["Acme", "Globex"])


def test_a_suggestion_to_withdraw_says_which_fact_and_does_it(factory, clock, auth) -> None:
    client = _client(factory, clock, _principal())
    said = {"subject": "Acme", "phrase": "likes", "value": "tea"}
    fact = client.post("/world/facts", json=said).json()
    with factory() as session:
        world = make_world_service(session, clock=clock)
        record_verdicts(world, WS, [Verdict(uuid.UUID(fact["id"]), False, "It says coffee.")])
        session.commit()
    people = _client(factory, clock, None)
    me = _bearer(_jwt())
    [proposal] = people.get("/world/proposals?kind=withdraw", headers=me).json()["items"]
    assert (proposal["about"]["text"], proposal["rationale"]) == (
        "Acme likes tea",
        "It says coffee.",
    )
    resp = _decide(people, proposal, _jwt())
    assert resp.status_code == 200, resp.text
    phrases = {f["phrase"] for f in people.get("/world/facts", headers=me).json()["items"]}
    assert "likes" not in phrases


def test_a_suggested_merge_shows_both_things_and_a_person_decides(factory, clock, auth) -> None:
    client = _client(factory, clock, _principal())
    for name, value in (("Northwind Health", "Oslo"), ("NH", "Oslo")):
        said = {"subject": name, "phrase": "is in", "value": value}
        assert client.post("/world/facts", json=said).status_code == 201
    with factory() as session:
        world = make_world_service(session, clock=clock)
        [pair] = pairs_to_ask(world, WS, changed_things(world, WS, embedded=False))
        record_answers(world, WS, [Answer(pair, "same", "Same initials.")], embedded=False)
        session.commit()
    people = _client(factory, clock, None)
    me = _bearer(_jwt())
    [proposal] = people.get("/world/proposals?kind=merge", headers=me).json()["items"]
    assert proposal["rationale"] == "Same initials."
    assert {t["label"]: [f["text"] for f in t["facts"]] for t in proposal["things"]} == {
        "Northwind Health": ["Northwind Health is in Oslo"],
        "NH": ["NH is in Oslo"],
    }
    assert people.get("/world/merges", headers=me).json()["items"] == []
    path = f"/world/proposals/{proposal['id']}/decision"
    agent = _bearer(_key(auth, "person-bound"))
    assert people.post(path, json={"accept": True}, headers=agent).status_code == 403
    resp = _decide(people, proposal, _jwt())
    assert resp.status_code == 200, resp.text
    [merge] = people.get("/world/merges", headers=me).json()["items"]
    with factory() as session:
        [row] = session.scalars(select(AuditLog).where(AuditLog.action == "world.proposal_decided"))
        assert {row.details["survivor_id"], row.details["merged_id"]} == {
            merge["survivor_id"],
            merge["merged_id"],
        }


# --- a second opinion (#766) ---------------------------------------------------- #


def test_a_person_sees_the_opinion_only_after_deciding(factory, clock, auth) -> None:
    people = _client(factory, clock, None)
    me = _bearer(_jwt())
    proposal = _suggest(people, _jwt(MEMBER2))
    with factory() as session:
        world = make_world_service(session, clock=clock)
        said = Opinion("reject", 0.93, "It says Oslo.")
        record_opinion(world, WS, Question(uuid.UUID(proposal["id"]), "", ""), said, model="m")
        session.commit()
    listed = people.get("/world/proposals", headers=me)
    [waits] = listed.json()["items"]
    assert (waits["status"], waits["gate"]) == ("proposed", {})
    assert waits["opinion"] == {"verdict": None, "confidence": None, "reason": ""}
    assert "Oslo" not in listed.text and "0.93" not in listed.text
    assert people.get("/world/facts", headers=me).json()["items"] == []

    decided = _decide(people, proposal, _jwt()).json()["proposal"]
    assert (decided["status"], decided["gate"]["decision"]) == ("accepted", "auto")
    assert decided["opinion"] == {
        "verdict": "reject",
        "confidence": 0.93,
        "reason": "It says Oslo.",
    }


def test_the_report_says_when_people_agree_often_enough(factory, clock) -> None:
    client = _client(factory, clock, _principal())

    def decide(*accepted: bool, verdict: str = "accept", confidence: float = 0.9) -> None:
        with factory() as session:
            world = make_world_service(session, clock=clock)
            for accept in accepted:
                proposal = world.create_proposal(
                    WS,
                    StatementInput(phrase="likes", subject_name="Acme", value=uuid.uuid4().hex),
                    proposer_kind=SourceKind.AGENT,
                    proposer="agent",
                )
                record_opinion(
                    world,
                    WS,
                    Question(proposal.id, "", ""),
                    Opinion(verdict, confidence),  # type: ignore[arg-type]
                    model="m",
                )
                world.decide_proposal(
                    WS, proposal.id, decider="user:a", accept=accept, reason="Because."
                )
            session.commit()

    def facts() -> tuple:
        items = client.get("/world/agreement").json()["items"]
        assert [item["kind"] for item in items] == [
            "fact",
            "link",
            "merge",
            "vocabulary",
            "withdraw",
        ]
        item = items[0]
        return item["n"], item["agreed"], item["bound"], item["meets_bar"]

    assert facts() == (0, 0, None, False)
    decide(*[True] * 72)
    decide(True, confidence=0.5)  # the gate would have held these
    decide(True, verdict="unsure")
    decide(False, False, True, verdict="reject")
    assert facts() == (72, 72, pytest.approx(0.9493, abs=0.0001), False)
    decide(True)
    assert facts() == (73, 73, pytest.approx(0.9500, abs=0.0001), True)
    decide(False)
    assert facts() == (74, 73, pytest.approx(0.9270, abs=0.001), False)
    item = client.get("/world/agreement").json()["items"][0]
    assert (item["rejects"], item["rejects_agreed"]) == (3, 2)


# --- accepting the easy ones (#767) ----------------------------------------------- #


def _agreed(session: Session, times: int) -> None:
    for _ in range(times):
        row = WorldProposal(
            workspace_id=WS,
            kind="fact",
            status="accepted",
            proposer_kind="agent",
            proposer="agent",
            gate={"decision": "auto"},
            decided_by=str(MEMBER2),
            decided_at=T0,
        )
        session.add(row)
        session.flush()
        session.add(WorldOpinion(workspace_id=WS, proposal_id=row.id, verdict="accept", model="m"))
    session.commit()


def test_an_admin_switches_it_on_above_the_bar_and_two_reversals_stop_it(
    factory, clock, auth, monkeypatch
) -> None:
    monkeypatch.setattr(auto_accept_module, "is_sampled", lambda _: False)
    client = _client(factory, clock, None)
    admin, member = _bearer(_jwt(role=UserRole.ADMIN)), _bearer(_jwt())
    path = "/world/settings/auto-accept"
    on = {"kind": "fact", "enabled": True}

    def fact_state() -> dict:
        [fact, link] = client.get(path, headers=member).json()["items"]
        assert (fact["kind"], link["kind"], link["enabled"]) == ("fact", "link", False)
        return fact

    assert (fact_state()["enabled"], fact_state()["bound"]) == (False, None)
    assert client.put(path, json=on, headers=member).status_code == 403
    key = _bearer(_key(auth, "person-bound", role=UserRole.ADMIN))
    assert client.put(path, json=on, headers=key).status_code == 403, "nor does a key"
    with factory() as session:
        _agreed(session, 72)
    refused = client.put(path, json=on, headers=admin)
    assert refused.status_code == 409
    assert "72 of 72, which is at least 94.9%" in refused.json()["detail"]
    assert client.put(path, json={**on, "kind": "merge"}, headers=admin).status_code == 422
    assert fact_state()["enabled"] is False
    with factory() as session:
        _agreed(session, 1)
    assert client.put(path, json=on, headers=admin).status_code == 200
    assert (fact_state()["enabled"], fact_state()["n"]) == (True, 73)

    for value in ("Berlin", "Oslo"):
        body = {"subject": "Acme", "phrase": "based in", "value": value}
        made = client.post("/world/proposals", json=body, headers=_bearer(_jwt(MEMBER2))).json()
        with factory() as session:
            world = make_world_service(session, clock=clock)
            question = Question(uuid.UUID(made["id"]), "", "")
            record_opinion(world, WS, question, Opinion("accept", 0.9), model="m")
            assert auto_accept_module.accept_if_easy(world, WS, question)
            session.commit()
    done = client.get("/world/proposals?automatic=true", headers=member).json()["items"]
    assert len(done) == 2
    for item in done:
        assert item["automatic"] and item["decided_by"].startswith("policy:world-auto@")
        assert (item["decided_by_name"], item["reversed_at"]) == (None, None)
        assert (item["gate"]["automatic"]["n"], item["opinion"]["verdict"]) == (73, "accept")

    def alerts(who: dict = admin) -> list[dict]:
        items = client.get("/inbox", headers=who).json()["items"]
        return [item for item in items if item["kind"] == "world_alert"]

    assert alerts() == []
    for item in done:
        taken = client.post(
            f"/world/facts/{item['fact_id']}/retract", json={"reason": "not_true"}, headers=member
        )
        assert taken.status_code == 200, taken.text
    state = fact_state()
    assert (state["enabled"], state["reversed"]) == (False, 2)
    [alert] = alerts()
    assert alerts(member) == [], "for those who can switch it on again"
    assert alert["title"] == "SCF stopped accepting facts by itself"
    assert alert["reason"] == "People reversed 2 of its decisions within 7 days"
    assert alert["id"].startswith("world_alert:auto:fact:2026-01-01T00:00:00")
    marked = client.get("/world/proposals?automatic=true", headers=member).json()["items"]
    assert all(item["reversed_at"] for item in marked)

    clock.tick(minutes=1)
    assert client.put(path, json=on, headers=admin).status_code == 200
    assert (fact_state()["enabled"], alerts()) == (True, [])


# --- what waits for a person, and the background (#771) --------------------------- #


def _document(session: Session, workspace: uuid.UUID, path: str, status: str, **more: object):
    row = WorldDocument(
        workspace_id=workspace,
        source_ref=path,
        path=path,
        version=1,
        content_hash="a",
        text="t",
        status=status,
        **more,
    )
    session.add(row)
    session.flush()
    return row


def test_each_queue_has_a_count_and_a_list_oldest_first_by_page(factory, clock, auth) -> None:
    client = _client(factory, clock, _principal())
    _declare_based_in(client)
    for value in ("Berlin", "Oslo"):
        _assert_based(client, value)
    for name in ("Globex", "Initech", "Umbrella"):
        said = {"subject": name, "phrase": "likes", "value": "tea", "confidence": 0.4}
        clock.tick(minutes=1)
        assert client.post("/world/facts", json=said).status_code == 201
    people = _client(factory, clock, None)
    suggested = []
    for value in ("one", "two", "three"):
        body = {"subject": "Acme", "phrase": "likes", "value": value}
        resp = people.post("/world/proposals", json=body, headers=_bearer(_jwt(MEMBER2)))
        suggested.append(resp.json()["id"])
    with factory() as session:
        for index, proposal_id in enumerate(suggested):
            row = session.get_one(WorldProposal, uuid.UUID(proposal_id))
            row.created_at = T0 + timedelta(minutes=index)
        for index, kind in enumerate(("merge", "link", "vocabulary")):
            session.add(
                WorldProposal(
                    workspace_id=WS,
                    kind=kind,
                    payload={},
                    proposer_kind="rule",
                    proposer="scf",
                    created_at=T0 + timedelta(hours=index),
                )
            )
        for index, path in enumerate(("a.md", "b.md")):
            at = T0 - timedelta(days=index)
            _document(session, WS, path, "failed", error="why", created_at=at)
        _document(session, WS, "gone.md", "failed", error="why", deleted_at=T0)
        _document(session, WS2, "theirs.md", "failed", error="why")
        session.commit()

    assert client.get("/world/queue").json() == {
        "suggestions": 3,
        "duplicates": 1,
        "links": 2,
        "contradictions": 1,
        "doubtful": 3,
        "failed_readings": 2,
    }

    def pages(path: str, **params: object) -> list[list[dict]]:
        found = []
        for offset in (0, 2):
            query = {**params, "limit": 2, "offset": offset}
            resp = client.get(path, params=query)
            assert resp.status_code == 200, resp.text
            found.append(resp.json()["items"])
        return found

    first, rest = pages("/world/proposals", kind="fact", sort="oldest", status="proposed")
    assert [p["id"] for p in first + rest] == suggested and len(first) == 2
    first, rest = pages("/world/facts", doubtful=True)
    things = client.get("/world/facts", params={"doubtful": True}).json()["things"]
    assert [things[f["subject_id"]]["label"] for f in first + rest] == [
        "Globex",
        "Initech",
        "Umbrella",
    ]
    first, rest = pages("/world/documents", failed=True)
    assert ([d["path"] for d in first], rest) == (["b.md", "a.md"], [])
    first, rest = pages("/world/conflicts", sort="oldest")
    assert (len(first), rest) == (1, [])


def test_a_person_confirms_a_low_confidence_fact_and_it_leaves_the_queue(
    factory, clock, auth
) -> None:
    client = _client(factory, clock, _principal())
    facts = []
    for name in ("Globex", "Initech"):
        said = {"subject": name, "phrase": "likes", "value": "tea", "confidence": 0.4}
        facts.append(client.post("/world/facts", json=said).json()["id"])
    with factory() as session:  # the model checked one before
        world = make_world_service(session, clock=clock)
        record_verdicts(world, WS, [Verdict(uuid.UUID(facts[0]), None)])
        session.commit()
    people = _client(factory, clock, None)
    me = _bearer(_jwt())

    def waits() -> list[str]:
        items = people.get("/world/facts", params={"doubtful": True}, headers=me).json()["items"]
        assert people.get("/world/queue", headers=me).json()["doubtful"] == len(items)
        return [item["id"] for item in items]

    def confirm(fact_id: str, headers: dict[str, str] = me) -> int:
        return people.post(f"/world/facts/{fact_id}/confirm", headers=headers).status_code

    assert confirm(facts[0], _bearer(_key(auth, "person-bound"))) == 403
    assert confirm(facts[0], _bearer(_jwt(role=UserRole.VIEWER))) == 403
    assert confirm(str(uuid.uuid4())) == 404
    assert sorted(waits()) == sorted(facts)

    assert confirm(facts[0]) == 204
    assert waits() == facts[1:]
    assert confirm(facts[1]) == 204
    assert waits() == []
    assert confirm(facts[1]) == 204  # again changes nothing
    kept = people.get("/world/facts", headers=me).json()["items"]
    assert {f["confidence"] for f in kept if f["id"] in facts} == {0.4}
    with factory() as session:
        rows = session.scalars(select(WorldCheck).where(WorldCheck.kind == "fact")).all()
        assert {(row.key, row.verdict, row.decided_by) for row in rows} == {
            (fact_id, "confirmed", str(MEMBER)) for fact_id in facts
        }
        said = session.scalars(select(AuditLog).where(AuditLog.action == "world.fact_confirmed"))
        assert {(str(row.target_id), row.actor_id) for row in said} == {
            (fact_id, MEMBER) for fact_id in facts
        }

    body = {"reason": "other"}
    assert people.post(f"/world/facts/{facts[0]}/retract", json=body, headers=me).is_success
    assert confirm(facts[0]) == 409


def test_contradictions_come_oldest_first(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    _declare_based_in(client)
    names = ["Zeta", "Acme", "Mid"]
    for name in names:
        for value in ("Berlin", "Oslo"):
            clock.tick(minutes=1)
            said = {
                "subject": name,
                "phrase": "based in",
                "predicate_key": "based_in",
                "value": value,
                "valid_from": "2020",
            }
            assert client.post("/world/facts", json=said).status_code == 201
    found = client.get("/world/conflicts", params={"sort": "oldest"}).json()["items"]
    assert [c["facts"][0]["text"].split()[0] for c in found] == names


def test_several_decisions_are_each_their_own_and_one_that_fails_leaves_the_rest(
    factory, clock, auth, monkeypatch
) -> None:
    order: list[str] = []
    lock, decide = WorldRepository.lock_names, world_work._decide
    monkeypatch.setattr(
        WorldRepository, "lock_names", lambda *a: (order.append("lock"), lock(*a))[1]
    )
    monkeypatch.setattr(world_work, "_decide", lambda *a: (order.append("decide"), decide(*a))[1])
    people = _client(factory, clock, None)

    def suggest(value: str, by: uuid.UUID) -> str:
        body = {"subject": "Acme", "phrase": "likes", "value": value}
        resp = people.post("/world/proposals", json=body, headers=_bearer(_jwt(by)))
        assert resp.status_code == 201, resp.text
        return resp.json()["id"]

    tea, own, coffee = suggest("tea", MEMBER2), suggest("milk", MEMBER), suggest("rum", MEMBER2)
    unknown = str(uuid.uuid4())
    body = {
        "decisions": [
            {"proposal_id": tea, "accept": True},
            {"proposal_id": own, "accept": True},
            {"proposal_id": unknown, "accept": True},
            {"proposal_id": coffee, "accept": False, "reason": "Never."},
        ]
    }
    agent = _bearer(_key(auth, "person-bound"))
    assert people.post("/world/proposals/decisions", json=body, headers=agent).status_code == 403

    me = _bearer(_jwt())
    order.clear()
    resp = people.post("/world/proposals/decisions", json=body, headers=me)
    assert resp.status_code == 200, resp.text
    assert order[:2] == ["lock", "decide"], "before a rejection locks any fact"
    items = {item["proposal_id"]: item for item in resp.json()["items"]}
    assert {k: item["decided"] for k, item in items.items()} == {
        tea: True,
        own: False,
        unknown: False,
        coffee: True,
    }
    assert all(items[k]["error"] and items[k]["proposal"] is None for k in (own, unknown))
    assert [items[k]["proposal"]["status"] for k in (tea, coffee)] == ["accepted", "rejected"]
    facts = people.get("/world/facts", headers=me).json()["items"]
    assert [f["value"] for f in facts if f["phrase"] == "likes"] == ["tea"]
    with factory() as session:
        rows = session.scalars(select(AuditLog).where(AuditLog.action == "world.proposal_decided"))
        assert {str(row.target_id) for row in rows} == {tea, coffee}

    too_many = {"decisions": [{"proposal_id": tea, "accept": True}] * 101}
    assert people.post("/world/proposals/decisions", json=too_many, headers=me).status_code == 422


def test_an_admin_retries_and_cancels_jobs_of_their_own_workspace(factory, clock) -> None:
    with factory() as session:
        source = KnowledgeSource(workspace_id=WS, kind="repo", name="Wiki", uri="w")
        session.add(source)
        session.flush()
        at = {"knowledge_source_id": source.id}
        ids = {
            "running": _document(session, WS, "r.md", "running", cost_usd=0.5, **at).id,
            "failed": _document(session, WS, "f.md", "failed", error="no reply", **at).id,
            "waiting": _document(
                session, WS, "w.md", "waiting", error="the daily limit is reached", **at
            ).id,
        }
        _document(session, WS, "done.md", "done", **at)
        theirs = _document(session, WS2, "theirs.md", "running").id
        job = WorldJob(workspace_id=WS, kind="refresh", dirty_at=T0, ran_at=T0, error="too long")
        their_job = WorldJob(workspace_id=WS2, kind="refresh", dirty_at=T0)
        sync = KnowledgeSyncRun(
            workspace_id=WS, knowledge_source_id=source.id, status=RunStatus.PENDING
        )
        session.add_all([job, their_job, sync])
        session.commit()
        job_id, their_job_id, sync_id = job.id, their_job.id, sync.id
    admin = _client(factory, clock, _principal(UserRole.ADMIN))

    def listed() -> dict[str, tuple]:
        items = admin.get("/world/jobs").json()["items"]
        return {i["name"]: (i["kind"], i["state"], i["reason"], i["cost_usd"]) for i in items}

    refresh = "Work out what follows from the facts"
    assert listed() == {
        "r.md": ("document", "running", None, 0.5),
        "f.md": ("document", "failed", "no reply", 0),
        "w.md": ("document", "waiting", "the daily limit is reached", 0),
        refresh: ("upkeep", "failed", "too long", 0),
        "Wiki": ("sync", "waiting", None, None),
    }
    states = [item["state"] for item in admin.get("/world/jobs").json()["items"]]
    assert states == ["running", "failed", "failed", "waiting", "waiting"]
    page = admin.get("/world/jobs", params={"limit": 2, "offset": 2}).json()
    assert ([i["state"] for i in page["items"]], page["next_cursor"]) == (["failed", "waiting"], 4)

    def act(kind: str, job_id: uuid.UUID, what: str, client: TestClient = admin) -> int:
        return client.post(f"/world/jobs/{kind}/{job_id}/{what}").status_code

    member = _client(factory, clock, _principal())
    assert act("document", ids["running"], "cancel", member) == 403
    assert act("document", theirs, "cancel") == 404
    assert act("upkeep", their_job_id, "cancel") == 404
    assert act("sync", job_id, "cancel") == 404
    assert act("document", ids["failed"], "cancel") == 409
    assert act("document", ids["running"], "retry") == 409

    assert act("document", ids["running"], "cancel") == 204
    assert act("document", ids["waiting"], "cancel") == 204
    assert act("document", ids["failed"], "retry") == 204
    assert act("upkeep", job_id, "retry") == 204
    assert act("sync", sync_id, "cancel") == 204
    assert {name: job[1] for name, job in listed().items()} == {
        "r.md": "cancelled",
        "w.md": "cancelled",
        "f.md": "waiting",
        refresh: "waiting",
    }
    with factory() as session:
        assert session.get_one(WorldDocument, theirs).status == "running"
        assert session.get_one(KnowledgeSyncRun, sync_id).status is RunStatus.CANCELLED
        actions = session.scalars(select(AuditLog.action).where(AuditLog.workspace_id == WS)).all()
        assert sorted(actions) == ["world.job_cancelled"] * 3 + ["world.job_retried"] * 2


def test_only_a_sync_a_person_can_start_is_retried(
    factory, clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []
    monkeypatch.setattr(
        knowledge_router, "enqueue_source_sync", lambda sid, **_: started.append(sid)
    )
    with factory() as session:
        runs = {}
        for name, kind, config in (
            ("Issues", "url", {"tracker": "github"}),
            ("Pushed", "repo", {}),
        ):
            source = KnowledgeSource(workspace_id=WS, kind=kind, name=name, uri=name, config=config)
            session.add(source)
            session.flush()
            run = KnowledgeSyncRun(
                workspace_id=WS, knowledge_source_id=source.id, status=RunStatus.FAILED
            )
            session.add(run)
            session.flush()
            runs[name] = (str(source.id), run.id)
        session.commit()
    admin = _client(factory, clock, _principal(UserRole.ADMIN))
    admin.app.dependency_overrides[knowledge_router.get_knowledge_session_factory] = (  # type: ignore[attr-defined]
        lambda: factory
    )
    items = admin.get("/world/jobs").json()["items"]
    assert {i["name"]: i["can_retry"] for i in items} == {"Issues": True, "Pushed": False}
    source_id, run_id = runs["Issues"]
    resp = admin.post(f"/world/jobs/sync/{run_id}/retry")
    assert (resp.status_code, started) == (204, [source_id])


def test_recent_changes_say_who_made_them_and_about_what(factory, clock) -> None:
    _add_member(factory)
    client = _client(factory, clock, _principal())
    fact = client.post(
        "/world/facts", json={"subject": "Acme", "phrase": "likes", "value": "tea"}
    ).json()
    assert client.post("/world/derive").status_code == 200
    with factory() as session:
        for workspace, action, actor in (
            (WS, "world.document_read", None),
            (WS, "board.task_created", MEMBER),
            (WS2, "world.fact_asserted", None),
        ):
            session.add(AuditLog(workspace_id=workspace, action=action, actor_id=actor))
        session.commit()
    body = client.get("/world/activity").json()
    seen = {i["action"]: (i["actor"], i["thing"], i["thing_id"]) for i in body["items"]}
    assert len(body["items"]) == len(seen) == 3
    assert seen["world.fact_asserted"] == ("Ada Lovelace", "Acme", fact["subject_id"])
    assert seen["world.document_read"] == (None, None, None)
    assert "world.derived" in seen
    assert "tea" not in client.get("/world/activity").text
    page = client.get("/world/activity", params={"limit": 2}).json()
    assert (len(page["items"]), page["next_cursor"]) == (2, 2)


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
    # The opinion is SCF's own (#766): one that is sent along is ignored.
    assert (proposal["gate"], proposal["opinion"]) == ({}, None)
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


def _jwt(
    user_id: uuid.UUID = MEMBER,
    workspace_id: uuid.UUID = WS,
    role: UserRole = UserRole.MEMBER,
) -> str:
    now = int(time.time())
    claims = SessionClaims(
        sub=user_id,
        wsid=workspace_id,
        role=role,
        email="ada@acme.test",
        exp=now + 3600,
        iat=now,
    )
    return encode_session_jwt(claims, secret=AUTH_SECRET)


def _key(
    auth: AuthService,
    kind: str,
    workspace_id: uuid.UUID = WS,
    role: UserRole = UserRole.MEMBER,
) -> str:
    """One of MEMBER's credentials, or (``unbound``) a key that is nobody's."""
    if kind == "agent":
        return auth.mint_agent_token(workspace_id=workspace_id, name="run", user_id=MEMBER)[1]
    return auth.api_keys.mint(
        workspace_id=workspace_id,
        name=kind,
        role=role,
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
    client.cookies.set("scf_session", _key(auth, "web-session"))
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
            select(AuditLog).where(AuditLog.action == "world.entity_changed").order_by(AuditLog.seq)
        ).all()
    assert (entry.actor_id, entry.target_id) == (MEMBER, uuid.UUID(thing))
    assert entry.details == {"renamed": True, "type_key": {"old": "firm", "new": "person"}}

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
            select(AuditLog).where(AuditLog.action == "world.fact_retracted").order_by(AuditLog.seq)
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


def test_a_document_of_more_than_a_page_is_queued_with_a_handle_to_poll(factory, clock) -> None:
    fake = FakeModelClient([])
    client = _client(factory, clock, _principal(), model_client=fake)
    token = "ghp_" + "a1" * 15
    text = "\n\n".join(f"Paragraph {n} says {'a word ' * 60}" for n in range(30)) + token
    body = {"source_ref": "big.md", "title": f"Big {token}", "text": text}

    resp = client.post("/world/ingest", json=body)

    assert resp.status_code == 202, resp.text
    queued = resp.json()
    assert (queued["status"], queued["source_ref"]) == ("pending", "big.md")
    assert queued["pages"] > 1
    assert fake.requests == []
    shown = client.get(f"/world/documents/{queued['document_id']}")
    assert (shown.status_code, shown.json()["status"]) == (200, "pending")
    with factory() as session:
        row = session.get_one(WorldDocument, uuid.UUID(queued["document_id"]))
        assert row.handed["actor"] and token not in f"{row.text}{row.handed}"

    # The same document again is the same reading; a new text takes the place of the old one.
    assert client.post("/world/ingest", json=body).json() == queued
    newer = client.post("/world/ingest", json={**body, "text": f"New.\n\n{text}"}).json()
    assert newer["document_id"] != queued["document_id"]
    assert client.get(f"/world/documents/{queued['document_id']}").json()["status"] == "cancelled"

    theirs = _client(factory, clock, _principal(workspace_id=WS2))
    assert theirs.get(f"/world/documents/{newer['document_id']}").status_code == 404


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


def test_documents_are_listed_by_source_and_status_for_their_own_workspace(
    factory: sessionmaker[Session], clock: FakeClock
) -> None:
    with factory() as session:
        sources = [
            KnowledgeSource(workspace_id=WS, kind="repo", name=name, uri=name) for name in "ab"
        ]
        session.add_all(sources)
        session.flush()
        for workspace, source, path, status in (
            (WS, sources[0].id, "done.md", "done"),
            (WS, sources[0].id, "failed.md", "failed"),
            (WS, sources[1].id, "b.md", "failed"),
            (WS2, sources[0].id, "theirs.md", "failed"),
        ):
            session.add(
                WorldDocument(
                    workspace_id=workspace,
                    knowledge_source_id=source,
                    source_ref=path,
                    path=path,
                    version=1,
                    content_hash="a",
                    text="never listed",
                    status=status,
                    error="why",
                )
            )
        session.commit()
        source_id = str(sources[0].id)
    client = _client(factory, clock, _principal(UserRole.VIEWER))

    everything = client.get("/world/documents")
    failed = client.get("/world/documents", params={"source": source_id, "status": "failed"})

    assert {d["path"] for d in everything.json()["items"]} == {"done.md", "failed.md", "b.md"}
    assert [(d["path"], d["error"]) for d in failed.json()["items"]] == [("failed.md", "why")]
    assert "never listed" not in everything.text


# --- removing a fact for good (#759) ------------------------------------------- #

ADMIN = UserRole.ADMIN
MARKER = "Quux-77 Harbour Street"


def _remove(client: TestClient, fact: dict, preview: dict, token: str, **extra: object):
    return client.post(
        f"/world/facts/{fact['id']}/removal",
        json={"reason_kind": "personal_data", "digest": preview["digest"], **extra},
        headers=_bearer(token),
    )


def _preview(client: TestClient, fact: dict, token: str, **params: object):
    return client.get(f"/world/facts/{fact['id']}/removal", params=params, headers=_bearer(token))


def _facts(client: TestClient, **params: str) -> list[dict]:
    """The facts but the names, which every thing has."""
    items = client.get("/world/facts", params=params).json()["items"]
    return [item for item in items if item["predicate_key"] != "known_as"]


@pytest.fixture
def recorded(factory, clock, auth) -> tuple[TestClient, dict]:
    """A fact recorded over the API, and the client that did it."""
    client = _client(factory, clock, None)
    client.headers.update(_bearer(_jwt()))
    _declare_based_in(client)
    fact = _assert_based(client, MARKER)
    clock.tick(days=1)
    return client, fact


def test_an_admin_removes_a_fact_for_good(factory, clock, recorded) -> None:
    client, fact = recorded
    admin = _jwt(MEMBER2, role=ADMIN)
    before = _facts(client)
    assert (before[0]["removed_at"], before[0]["removed_reason"]) == (None, None)

    preview = _preview(client, fact, admin).json()
    assert preview["facts"] == [
        {"id": fact["id"], "subject": "Acme", "phrase": "based in", "target": MARKER}
    ]
    assert (preview["optional"], preview["counts"]["world_fact"]) == ([], 1)
    resp = _remove(client, fact, preview, admin)
    assert resp.status_code == 200, resp.text
    assert resp.json()["fact_ids"] == [fact["id"]]

    # Gone from now, and "removed" at the moment it was known.
    clock.tick(days=1)
    assert _facts(client) == []
    [past] = [item for item in _facts(client, as_of=T0.isoformat()) if item["removed_at"]]
    assert (past["id"], past["removed_reason"]) == (fact["id"], "personal_data")
    assert past["removed_at"].startswith("2026-01-02")
    assert past["invalidated_reason"] == "removed"
    assert (past["phrase"], past["value"]) == ("[removed]", "[removed]")
    profile = client.get(f"/world/entities/{fact['subject_id']}", params={"as_of": T0.isoformat()})
    reasons = {item["id"]: item["removed_reason"] for item in profile.json()["facts"]}
    assert reasons[fact["id"]] == "personal_data"

    # A person who states it again is told, and nothing is stored.
    again = client.post(
        "/world/facts",
        json={
            "subject": "acme",
            "phrase": "based in",
            "predicate_key": "based_in",
            "value": MARKER,
        },
    )
    assert again.status_code == 409
    assert _facts(client) == []
    # It can't be removed twice.
    assert _preview(client, fact, admin).status_code == 409


def test_every_removal_is_in_the_audit_log_without_the_words(factory, clock, recorded) -> None:
    client, fact = recorded
    admin = _jwt(MEMBER2, role=ADMIN)
    preview = _preview(client, fact, admin).json()
    removal = _remove(client, fact, preview, admin).json()

    with factory() as session:
        rows = list(
            session.scalars(
                select(AuditLog).where(AuditLog.action.like("world.%")).order_by(AuditLog.seq)
            )
        )
    [entry] = [row for row in rows if row.action == "world.fact_removed"]
    assert (entry.target_id, entry.actor_id) == (uuid.UUID(fact["id"]), MEMBER2)
    assert entry.details == {
        "removal_id": removal["id"],
        "reason_kind": "personal_data",
        "fact_ids": [fact["id"]],
        "counts": preview["counts"],
    }
    of_facts = [row for row in rows if not row.action.startswith("world.relation_")]
    for words in (MARKER, "based in", "Acme"):
        assert not any(words in json.dumps(row.details) for row in of_facts)
    checked = client.post("/audit/verify", json={}, headers=_bearer(admin))
    assert checked.status_code == 200, checked.text
    assert checked.json()["ok"] is True


@pytest.mark.parametrize("who", ["member", "admin's key", "agent", "viewer"])
def test_only_an_admin_signed_in_on_the_web_removes(
    factory, clock, auth, recorded, who: str
) -> None:
    client, fact = recorded
    token = {
        "member": lambda: _jwt(MEMBER2),
        "viewer": lambda: _jwt(MEMBER2, role=UserRole.VIEWER),
        "admin's key": lambda: _key(auth, "person-bound", role=ADMIN),
        "agent": lambda: _key(auth, "agent"),
    }[who]()
    preview = _preview(client, fact, _jwt(MEMBER2, role=ADMIN)).json()

    assert _preview(client, fact, token).status_code == 403
    assert _remove(client, fact, preview, token).status_code == 403
    assert _facts(client)[0]["value"] == MARKER


def test_another_workspaces_admin_finds_no_fact_to_remove(clock, recorded) -> None:
    client, fact = recorded
    theirs = _jwt(MEMBER2, WS2, ADMIN)
    assert _preview(client, fact, theirs).status_code == 404
    assert _remove(client, fact, {"digest": "x"}, theirs).status_code == 404


def test_what_changed_since_the_preview_is_shown_before_anything_goes(clock, recorded) -> None:
    client, fact = recorded
    admin = _jwt(MEMBER2, role=ADMIN)
    preview = _preview(client, fact, admin).json()
    other = client.post(
        "/world/facts",
        json={"subject": "Globex", "phrase": "ships from", "value": MARKER},
    ).json()

    resp = _remove(client, fact, preview, admin)

    assert resp.status_code == 409
    new = resp.json()["detail"]["preview"]
    assert [item["id"] for item in new["optional"]] == [other["id"]]
    assert len(_facts(client)) == 2
    ticked = _preview(client, fact, admin, also_fact_ids=other["id"]).json()
    assert {item["id"] for item in ticked["facts"]} == {fact["id"], other["id"]}
    resp = _remove(client, fact, ticked, admin, also_fact_ids=[other["id"]])
    assert resp.status_code == 200, resp.text
    assert _facts(client) == []


# --- versions of a document, and deleting it (#761) ----------------------------- #


@pytest.fixture
def library(factory, auth) -> tuple[TestClient, dict[str, str]]:
    """A document with two versions in a synced source; the ids of both, and of a fact."""
    now = FakeClock()
    now.now = datetime.now(UTC)
    with factory() as session:
        source = KnowledgeSource(workspace_id=WS, kind="repo", name="docs", uri="docs")
        session.add(source)
        session.commit()
        ref = document_ref(source.id, "guide.md")
        PgVectorStore(factory, None).index(
            str(source.id), [Chunk(content="guide.md\nOrion uses Postgres", path="guide.md")]
        )
        world = make_world_service(session, clock=now)
        fact = world.assert_input(
            WS,
            StatementInput(subject_name="Orion", phrase="uses", value="Postgres"),
            source_kind=SourceKind.DOCUMENT,
            actor="scf:reading",
        ).fact
        ids = {"source": str(source.id), "fact": str(fact.id)}
        for version in (1, 2):
            row = WorldDocument(
                workspace_id=WS,
                knowledge_source_id=source.id,
                source_ref=ref,
                path="guide.md",
                version=version,
                content_hash=str(version),
                text=f"# Guide {version}\n\nOrion uses Postgres.",
                status="done",
            )
            session.add(row)
            session.flush()
            ids[f"v{version}"] = str(row.id)
        world.repository.insert_evidence(
            WS,
            fact_id=fact.id,
            source_ref=ref,
            chunk_index=0,
            quote="Orion uses Postgres",
            start_offset=0,
            end_offset=19,
            doc_time=None,
            document_id=uuid.UUID(ids["v1"]),
            now=now(),
        )
        session.commit()
    client = _client(factory, now, None)
    client.headers.update(_bearer(_jwt()))
    return client, ids


def test_a_quote_names_the_version_it_was_read_from(library) -> None:
    client, ids = library
    [fact] = _facts(client)
    assert [quote["document_id"] for quote in fact["evidence"]] == [ids["v1"]]

    page = client.get(f"/world/documents/{ids['v1']}").json()
    assert (page["version"], page["text"]) == (1, "# Guide 1\n\nOrion uses Postgres.")
    assert page["read_facts"] == [
        {
            "id": ids["fact"],
            "subject": "Orion",
            "subject_id": fact["subject_id"],
            "phrase": "uses",
            "target": "Postgres",
        }
    ]
    versions = client.get(f"/world/documents/{ids['v1']}/versions").json()["items"]
    assert [item["version"] for item in versions] == [2, 1]
    newest = client.get("/world/documents", params={"latest": True}).json()["items"]
    assert [item["id"] for item in newest] == [ids["v2"]]

    theirs = _bearer(_jwt(MEMBER2, WS2))
    for path in ("", "/versions"):
        got = client.get(f"/world/documents/{ids['v1']}{path}", headers=theirs)
        assert got.status_code == 404
    assert client.delete(f"/world/documents/{ids['v1']}", headers=theirs).status_code == 404


def test_a_speaker_is_named_in_one_recording_by_a_person(factory, library) -> None:
    client, ids = library
    url = f"/world/documents/{ids['v2']}"
    assert client.get(url).json()["speakers"] == {}
    assert client.put(f"{url}/speakers/Speaker 1", json={"name": "Ada"}).status_code == 404
    marks = [f"<!-- time 0:00:0{n} 0:00:0{n + 1} Speaker {n % 2 + 1} -->" for n in range(4)]
    with factory() as session:
        document = session.get_one(WorldDocument, uuid.UUID(ids["v2"]))
        document.text = "\n\nYes.\n\n".join(marks)
        session.commit()
    unnamed = {"Speaker 1": None, "Speaker 2": None}
    assert client.get(url).json()["speakers"] == unnamed

    for name in ("Ada", " Ada  Lovelace "):
        named = client.put(f"{url}/speakers/Speaker 2", json={"name": name})
        assert named.status_code == 200, named.text
    assert named.json() == {"Speaker 1": None, "Speaker 2": "Ada Lovelace"}
    assert client.get(url).json()["speakers"] == named.json()
    assert client.get(f"/world/documents/{ids['v1']}").json()["speakers"] == {}

    for label, name, status in (
        ("Speaker 3", "Bo", 404),
        ("Speaker 1", "  ", 422),
        ("Speaker 1", "x" * 201, 422),
        ("Speaker 1", "ghp_" + "a1B2" * 9, 422),
    ):
        refused = client.put(f"{url}/speakers/{label}", json={"name": name})
        assert refused.status_code == status, name
    theirs = _bearer(_jwt(MEMBER2, WS2))
    other = client.put(f"{url}/speakers/Speaker 1", json={"name": "Eve"}, headers=theirs)
    assert other.status_code == 404

    assert client.put(f"{url}/speakers/Speaker 2", json={"name": None}).json() == unnamed
    with factory() as session:
        of = AuditLog.action == "world.speaker_named"
        entries = session.scalars(select(AuditLog.details).where(of).order_by(AuditLog.seq)).all()
        assert entries[-1] == {"label": "Speaker 2", "named": False}
        assert "Ada" not in str(entries)


def test_a_document_is_deleted_and_brought_back(factory, library) -> None:
    client, ids = library
    url = f"/world/documents/{ids['v2']}"

    def paths() -> list[str | None]:
        with factory() as session:
            return list(session.scalars(select(RetrievalChunk.path)))

    gone = client.delete(url)
    assert gone.status_code == 200, gone.text
    assert gone.json()["fact_ids"] == [ids["fact"]]
    assert gone.json()["document"]["can_restore"] is True
    assert (paths(), _facts(client)) == ([], [])
    assert client.get(f"/world/documents/{ids['v1']}").json()["deleted_at"] is not None
    assert client.delete(url).status_code == 409

    back = client.post(f"{url}/restore")
    assert back.status_code == 200, back.text
    assert (back.json()["document"]["deleted_at"], len(back.json()["fact_ids"])) == (None, 1)
    assert paths() == ["guide.md"]
    assert [(f["phrase"], f["value"]) for f in _facts(client)] == [("uses", "Postgres")]
    assert client.post(f"{url}/restore").status_code == 409
    with factory() as session:
        entries = session.scalars(
            select(AuditLog).where(AuditLog.target_type == "world_document").order_by(AuditLog.seq)
        )
        assert [(entry.action, entry.details) for entry in entries] == [
            ("world.document_deleted", {"fact_ids": gone.json()["fact_ids"]}),
            ("world.document_restored", {"fact_ids": back.json()["fact_ids"]}),
        ]


@pytest.mark.parametrize("who", ["viewer", "key", "agent"])
def test_only_a_person_signed_in_with_write_access_deletes_a_document(library, auth, who) -> None:
    client, ids = library
    token = {
        "viewer": lambda: _jwt(MEMBER2, role=UserRole.VIEWER),
        "key": lambda: _key(auth, "person-bound"),
        "agent": lambda: _key(auth, "agent"),
    }[who]()
    url = f"/world/documents/{ids['v1']}"
    assert client.delete(url, headers=_bearer(token)).status_code == 403
    assert client.post(f"{url}/restore", headers=_bearer(token)).status_code == 403
    assert len(_facts(client)) == 1


# --- export (#776) ----------------------------------------------------------- #


def _exports(factory) -> list[tuple[str, dict]]:
    with factory() as session:
        rows = session.scalars(
            select(AuditLog).where(AuditLog.action == "world.exported").order_by(AuditLog.seq)
        )
        return [(row.result, row.details) for row in rows]


@pytest.mark.parametrize("format,suffix", [("turtle", "ttl"), ("jsonld", "jsonld")])
def test_an_admin_exports_the_facts_and_the_vocabulary(factory, format, suffix) -> None:
    client = _client(factory, FakeClock(), _principal(UserRole.ADMIN))
    client.app.dependency_overrides.pop(get_world_service)  # recorded now, by the real clock
    _declare_based_in(client)
    _assert_based(client, "Berlin")

    facts = client.get("/world/export", params={"format": format})
    before = client.get("/world/export", params={"format": format, "as_of": "2020-01-01T00:00Z"})
    vocabulary = client.get("/world/export/ontology", params={"format": format})

    assert facts.status_code == 200, facts.text
    assert facts.headers["content-disposition"] == f'attachment; filename="world-facts.{suffix}"'
    assert ("Berlin" in facts.text, "Berlin" in before.text) == (True, False)
    assert "relation:based_in" in vocabulary.text
    of_facts, of_before, of_vocabulary = _exports(factory)
    assert of_facts[0] == "success"
    # The name is a fact too.
    assert (of_facts[1]["facts"], of_facts[1]["things"]) == (2, 1)
    assert of_before[1]["facts"] == 0
    assert of_before[1]["as_of"].startswith("2020-01-01")
    assert (of_vocabulary[1]["what"], of_vocabulary[1]["format"]) == ("vocabulary", format)


def test_an_export_takes_a_time_without_a_zone_as_utc(factory) -> None:
    client = _client(factory, FakeClock(), _principal(UserRole.ADMIN))
    client.app.dependency_overrides.pop(get_world_service)
    later = {"subject": "Acme", "phrase": "sells", "value": "nails", "valid_from": "2030-01-01"}
    assert client.post("/world/facts", json=later).status_code == 201

    params = {"at": "2026-03-15T00:00", "as_of": "2099-01-01T00:00"}
    export = client.get("/world/export", params=params)

    assert '"upcoming"' in export.text
    assert "# Complete" in export.text
    [(result, details)] = _exports(factory)
    assert (result, details["at"]) == ("success", "2026-03-15T00:00:00+00:00")
    assert details["as_of"] == "2099-01-01T00:00:00+00:00"


@pytest.mark.parametrize("role", [UserRole.MEMBER, UserRole.VIEWER])
def test_only_an_admin_exports(factory, clock, role) -> None:
    client = _client(factory, clock, _principal(role))
    assert client.get("/world/export").status_code == 403
    assert client.get("/world/export/ontology").status_code == 403
    assert _exports(factory) == []


def test_an_export_that_fails_half_way_does_not_look_whole(factory, monkeypatch) -> None:
    client = _client(factory, FakeClock(), _principal(UserRole.ADMIN))
    client.app.dependency_overrides.pop(get_world_service)
    _assert_unkeyed = {"subject": "Acme", "phrase": "sells", "value": "nails"}
    assert client.post("/world/facts", json=_assert_unkeyed).status_code == 201

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("the database went away")

    monkeypatch.setattr(WorldModelService, "disputed_facts", broken)
    received = ""
    with (
        pytest.raises(RuntimeError, match="went away"),
        client.stream("GET", "/world/export") as response,
    ):
        for piece in response.iter_text():
            received += piece

    assert "# Complete" not in received
    [(result, details)] = _exports(factory)
    assert (result, details["facts"], details["things"]) == ("failure", 0, 1)


# --- vocabulary imports (#787) ----------------------------------------------- #

IMPORTS = "/world/ontology/imports"
PACK = {"pack": "software_teams"}
A_FILE = """
@prefix : <https://vocab.test/> . @prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
:Team a owl:Class ; rdfs:label "Crew" .
:Guild a owl:Class ; rdfs:label "Guild" .
"""


def _vocabulary(client: TestClient) -> dict:
    return {
        item["key"]: item["label"]
        for path in ("classes", "relations")
        for item in client.get(f"/world/ontology/{path}").json()["items"]
    }


def _look(client: TestClient, body: dict) -> dict:
    resp = client.post(f"{IMPORTS}/preview", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _import(client: TestClient, body: dict, **more: object):
    version = _look(client, body)["version"]
    return client.post(IMPORTS, json={**body, "version": version, **more})


def test_a_pack_is_previewed_imported_and_taken_out(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    before = _vocabulary(client)
    listed = client.get("/world/ontology/packs").json()["items"]
    assert [pack["key"] for pack in listed] == ["organisation_suppliers", "software_teams"]
    assert all(
        pack["source"] and pack["licence"] == "Apache-2.0" and not pack["imported"]
        for pack in listed
    )

    preview = _look(client, PACK)
    assert {"service", "repository", "team"} <= {
        item["theirs"]["key"] for item in preview["new"] if item["entry"] == "class"
    }
    assert (preview["different"], preview["already_imported"]) == ([], False)
    assert _vocabulary(client) == before  # A preview changes nothing.

    resp = _import(client, PACK)
    assert resp.status_code == 201, resp.text
    row = resp.json()
    assert (row["entries"], row["licence"]) == (len(preview["new"]), "Apache-2.0")
    assert len(_vocabulary(client)) == len(before) + len(preview["new"])
    assert {
        pack["key"]: pack["imported"]
        for pack in client.get("/world/ontology/packs").json()["items"]
    } == {"organisation_suppliers": False, "software_teams": True}

    # The same again: an empty preview, and the import that is there.
    again = _look(client, PACK)
    assert (again["new"], again["different"], again["already_imported"]) == ([], [], True)
    assert _import(client, PACK).json() == row

    # Unless an entry is gone: then it finishes that import.
    gone = next(i["theirs"]["key"] for i in preview["new"] if i["entry"] == "relation")
    assert client.delete(f"/world/ontology/relations/{gone}").status_code == 204
    assert [item["theirs"]["key"] for item in _look(client, PACK)["new"]] == [gone]
    assert _import(client, PACK).json() == row

    other = _client(factory, clock, _principal(workspace_id=WS2))
    assert other.get(IMPORTS).json()["items"] == []
    assert other.delete(f"{IMPORTS}/{row['id']}").status_code == 404

    client.post(
        "/world/facts",
        json={"subject": "Blue", "subject_type": "team", "phrase": "sells", "value": "w"},
    )
    refused = client.delete(f"{IMPORTS}/{row['id']}")
    assert refused.status_code == 409
    assert "team" in refused.json()["detail"].lower()
    assert len(client.get(IMPORTS).json()["items"]) == 1

    with factory() as session:
        audited = session.scalars(
            select(AuditLog.action)
            .where(AuditLog.target_type == "world_vocabulary_import")
            .order_by(AuditLog.seq)
        ).all()
    assert audited == ["world.vocabulary_imported"] * 2


def test_taking_an_unused_import_out_leaves_the_vocabulary_as_it_was(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    before = _vocabulary(client)
    row = _import(client, {"pack": "organisation_suppliers"}).json()
    assert client.delete(f"{IMPORTS}/{row['id']}").status_code == 204
    assert _vocabulary(client) == before
    assert client.get(IMPORTS).json()["items"] == []
    with factory() as session:
        removed = AuditLog.action == "world.vocabulary_import_removed"
        details = session.scalars(select(AuditLog.details).where(removed)).one()
    assert details["removed"] == len(details["entries"]) > 0
    assert {"key", "label"} <= details["entries"][0].keys()


def test_an_import_is_refused_when_the_vocabulary_changed_since_the_preview(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    version = _look(client, PACK)["version"]
    client.post("/world/ontology/classes", json={"key": "guild", "label": "Guild"})
    before = _vocabulary(client)
    assert client.post(IMPORTS, json={**PACK, "version": version}).status_code == 409
    assert _vocabulary(client) == before


def test_a_file_goes_to_the_file_reader_and_changes_only_what_is_chosen(
    factory, clock, monkeypatch
) -> None:
    client = _client(factory, clock, _principal())
    client.post("/world/ontology/classes", json={"key": "team", "label": "Team"})
    body = {"file": {"name": "crew.ttl", "format": "turtle", "content": A_FILE}}
    assert client.get(IMPORTS).json()["files"] is False
    assert client.post(f"{IMPORTS}/preview", json=body).status_code == 503

    monkeypatch.setenv(READER_URL_ENV, "http://127.0.0.1:1")
    assert client.post(f"{IMPORTS}/preview", json=body).status_code == 503  # It is down.
    reader = serve("127.0.0.1", 0)
    threading.Thread(target=reader.serve_forever, daemon=True).start()
    monkeypatch.setenv(READER_URL_ENV, f"http://127.0.0.1:{reader.server_address[1]}")
    assert client.get(IMPORTS).json()["files"] is True
    preview = _look(client, body)
    assert [item["theirs"]["label"] for item in preview["new"]] == ["Guild"]
    assert [(i["mine"]["label"], i["theirs"]["label"]) for i in preview["different"]] == [
        ("Team", "Crew")
    ]
    row = _import(client, body).json()
    assert row["name"] == "crew.ttl"
    assert _vocabulary(client)["team"] == "Team"  # Kept, for nobody chose theirs.
    client.delete(f"{IMPORTS}/{row['id']}")
    _import(client, body, use_theirs=[{"entry": "class", "key": "team"}])
    assert _vocabulary(client)["team"] == "Crew"

    broken = {"file": {**body["file"], "content": A_FILE + ":X a ] .\n"}}
    refused = client.post(f"{IMPORTS}/preview", json=broken)
    assert refused.status_code == 422
    assert "line" in refused.json()["detail"]
    reader.shutdown()
    reader.server_close()


def test_a_file_reader_that_answers_something_else_is_not_available(
    factory, clock, monkeypatch
) -> None:
    client = _client(factory, clock, _principal())
    monkeypatch.setenv(READER_URL_ENV, "http://127.0.0.1:1")
    body = {"file": {"name": "crew.ttl", "format": "turtle", "content": A_FILE}}
    for answer in ({}, {"kinds": "the words of a file"}):
        monkeypatch.setattr(world_vocabulary, "ask_reader", lambda *_, said=answer: said)
        resp = client.post(f"{IMPORTS}/preview", json=body)
        assert resp.status_code == 503, resp.text
        assert "the words" not in resp.text


# Its requests run at once, and the SQLite fixture has one connection for all threads.
@pytest.mark.parametrize("db_engine", ["postgres"], indirect=True)
def test_two_vocabularies_are_opened_at_a_time_and_a_third_does_not_wait(
    factory, clock, monkeypatch
) -> None:
    client = _client(factory, clock, _principal())
    monkeypatch.setenv(READER_URL_ENV, "http://127.0.0.1:1")
    opening, go_on = threading.Semaphore(0), threading.Event()

    def ask(*_: object) -> dict:
        opening.release()
        assert go_on.wait(30)
        return {"kinds": [], "relations": [], "unused": [], "imports": []}

    monkeypatch.setattr(world_vocabulary, "ask_reader", ask)
    body = {"file": {"name": "crew.ttl", "format": "turtle", "content": A_FILE}}
    with ThreadPoolExecutor(2) as pool:
        first = [pool.submit(client.post, f"{IMPORTS}/preview", json=body) for _ in range(2)]
        try:
            assert all(opening.acquire(timeout=30) for _ in first)
            third = client.post(f"{IMPORTS}/preview", json=body)
            pack = client.post(f"{IMPORTS}/preview", json=PACK)
        finally:
            go_on.set()
        assert [one.result().status_code for one in first] == [200, 200]
    assert (third.status_code, pack.status_code) == (503, 200)
    assert "try again" in third.json()["detail"]
    assert client.post(f"{IMPORTS}/preview", json=body).status_code == 200


def test_only_these_routes_take_a_body_larger_than_the_rest(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    large = "x" * (create_app().state.settings.max_body_bytes + 1)
    assert client.post(f"{IMPORTS}/preview", json={"pack": large}).status_code == 404
    entry = {"key": "a", "label": large}
    assert client.post("/world/ontology/classes", json=entry).status_code == 413


@pytest.mark.parametrize("body", [{}, {**PACK, "file": {"name": "a", "format": "turtle"}}])
def test_an_import_names_a_pack_or_a_file(factory, clock, body) -> None:
    client = _client(factory, clock, _principal())
    assert client.post(f"{IMPORTS}/preview", json=body).status_code == 422


@pytest.mark.parametrize("who", ["viewer", "key", "agent"])
def test_only_a_person_signed_in_with_write_access_imports(factory, clock, auth, who) -> None:
    _add_member(factory)
    client = _client(factory, clock, None)
    token = {
        "viewer": lambda: _jwt(MEMBER2, role=UserRole.VIEWER),
        "key": lambda: _key(auth, "person-bound"),
        "agent": lambda: _key(auth, "agent"),
    }[who]()
    for method, path, body in (
        ("POST", f"{IMPORTS}/preview", PACK),
        ("POST", IMPORTS, {**PACK, "version": "x"}),
        ("DELETE", f"{IMPORTS}/{uuid.uuid4()}", None),
    ):
        resp = client.request(method, path, json=body, headers=_bearer(token))
        assert resp.status_code == 403, f"{method} {path}: {resp.text}"


# --- what if (#783) ----------------------------------------------------------- #


def _scenario(client: TestClient, *changes: dict, headers: dict | None = None, **more) -> dict:
    made = client.post("/world/scenarios", json={"name": "Plan B", **more}, headers=headers)
    assert made.status_code == 201, made.text
    path = f"/world/scenarios/{made.json()['id']}/changes"
    kept = client.put(path, json={"changes": list(changes)}, headers=headers)
    assert kept.status_code == 200, kept.text
    return kept.json()


def test_a_scenario_shows_what_would_follow_and_becomes_suggestions(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    definition = _risk(client)
    rule = {"key": "risk", "name": "Risk", "definition": definition, "enabled": True}
    assert client.post("/world/rules", json=rule).status_code == 201
    _declare_based_in(client)
    berlin = _assert_based(client, "Berlin")
    clock.tick(minutes=1)
    contract = {
        "subject": "Acme",
        "phrase": "contract",
        "predicate_key": "contract",
        "object": "Initech",
    }
    moved = {
        "subject_id": berlin["subject_id"],
        "phrase": "based in",
        "predicate_key": "based_in",
        "value": "Paris",
        "valid_from": "2020",
    }
    also = {**moved, "value": "Rome"}
    scenario = _scenario(
        client,
        {"action": "add", "statement": contract},
        {"action": "change", "fact_id": berlin["id"], "statement": moved},
        {"action": "add", "statement": also},
    )
    assert (scenario["owner_name"], scenario["can_edit"]) == (f"{MEMBER}@test.local", True)
    assert [(c["fact"], c["text"]) for c in scenario["changes"]] == [
        (None, "Acme contract Initech"),
        ("Acme based in Berlin", "Acme based in Paris"),
        (None, "Acme based in Rome"),
    ]
    assert scenario["changes"][1]["statement"]["value"] == "Paris"
    assert client.get(f"/world/scenarios/{scenario['id']}").json() == scenario
    # The screen sends them back as it got them, with one more or one less.
    again = [{k: c[k] for k in ("action", "fact_id", "statement")} for c in scenario["changes"]]
    path = f"/world/scenarios/{scenario['id']}/changes"
    assert client.put(path, json={"changes": again}).json() == scenario
    [listed] = client.get("/world/scenarios").json()["items"]
    assert listed == {k: v for k, v in scenario.items() if k != "changes"}

    clock.tick(minutes=1)
    client.post("/world/facts", json={"subject": "Acme", "phrase": "sells", "value": "nails"})
    result = client.get(f"/world/scenarios/{scenario['id']}/result")
    assert result.status_code == 200, result.text
    seen = result.json()
    assert (seen["refused"], seen["problems"], seen["added"]) == (None, [], [])
    [gone] = seen["gone"]
    assert (gone["text"], gone["rule"], gone["because"]) == ("Acme label at risk", "rule:risk", [])
    [conflict] = seen["conflicts"]
    assert sorted(conflict["facts"]) == ["Acme based in Paris", "Acme based in Rome"]
    # What really changed is told apart, and is no part of the scenario.
    assert [item["fact"]["value"] for item in seen["changed"]["items"]] == ["nails"]
    assert seen["changed"]["next_cursor"] is None

    path = f"/world/scenarios/{scenario['id']}/suggest"
    made = client.post(path)
    assert (made.status_code, len(made.json()["proposal_ids"])) == (201, 4)
    assert client.post(path).status_code == 409
    waiting = client.get("/world/proposals").json()["items"]
    assert {item["status"] for item in waiting} == {"proposed"}
    assert {item["rationale"] for item in waiting} == {'From the scenario "Plan B".'}
    [old] = [item for item in waiting if item["kind"] == "withdraw"]
    assert old["about"]["text"] == "Acme based in Berlin"
    decide = f"/world/proposals/{old['id']}/decision"
    assert client.post(decide, json={"accept": True}).status_code == 403
    other = _client(factory, clock, _principal(user_id=MEMBER2))
    assert other.post(decide, json={"accept": True}).status_code == 200


def test_only_its_owner_or_an_admin_changes_a_scenario(factory, clock, auth) -> None:
    client = _client(factory, clock, None)
    fact = {"action": "add", "statement": {"subject": "Acme", "phrase": "is", "value": "big"}}
    scenario = _scenario(client, fact, headers=_bearer(_jwt()))
    path = f"/world/scenarios/{scenario['id']}"

    def tried(token: str) -> list[int]:
        """Opening it, then changing it in each way."""
        me = _bearer(token)
        return [
            client.get(path, headers=me).status_code,
            client.get(f"{path}/result", headers=me).status_code,
            client.patch(path, json={"name": "Mine"}, headers=me).status_code,
            client.put(f"{path}/changes", json={"changes": []}, headers=me).status_code,
            client.delete(path, headers=me).status_code,
        ]

    assert tried(_jwt(user_id=MEMBER2)) == [200, 200, 403, 403, 403]
    assert tried(_jwt(role=UserRole.VIEWER)) == [200, 200, 403, 403, 403]
    assert tried(_jwt(workspace_id=WS2)) == [404] * 5
    for kind in ("agent", "person-bound"):  # no agent and no key sees one, by any way
        assert tried(_key(auth, kind)) == [403] * 5
        assert client.get("/world/scenarios", headers=_bearer(_key(auth, kind))).status_code == 403
    assert client.get(path, headers=_bearer(_jwt())).json() == scenario
    assert tried(_jwt(user_id=MEMBER2, role=UserRole.ADMIN)) == [200, 200, 200, 200, 204]
    assert client.get(path, headers=_bearer(_jwt())).status_code == 404
    with factory() as session:
        rows = session.scalars(
            select(AuditLog).where(AuditLog.target_type == "world_scenario").order_by(AuditLog.seq)
        )
        said = [(row.action, row.details) for row in rows]
    assert said == [
        ("world.scenario_created", {}),
        ("world.scenario_updated", {}),
        ("world.scenario_updated", {}),
        ("world.scenario_updated", {}),
        ("world.scenario_deleted", {}),
    ]


def test_a_scenario_says_which_change_is_wrong(factory, clock) -> None:
    client = _client(factory, clock, _principal())
    path = f"/world/scenarios/{_scenario(client)['id']}"
    said = {"subject": "Acme", "phrase": "is", "value": "big"}
    for change, code in (
        ({"action": "add"}, 422),
        ({"action": "withdraw", "fact_id": str(uuid.uuid4())}, 404),
        ({"action": "add", "statement": {**said, "subject_id": str(uuid.uuid4())}}, 422),
        ({"action": "add", "statement": {**said, "valid_from": "someday"}}, 422),
        ({"action": "add", "statement": {**said, "predicate_key": "nope"}}, 422),
    ):
        reply = client.put(f"{path}/changes", json={"changes": [change]})
        assert reply.status_code == code, reply.text
    many = {"changes": [{"action": "add", "statement": said}] * 201}
    assert client.put(f"{path}/changes", json=many).status_code == 422
    assert client.patch(path, json={"as_of": "2999-01-01T00:00:00Z"}).status_code == 422
    # What Postgres can't store, or no clock can hold.
    odd = [{"name": "a\x00b"}, {"name": "a\ud800"}, {"\ud800": 1}]
    odd += [{"name": "x", key: "0001-01-01T00:00:00+05:00"} for key in ("at", "as_of")]
    for body in odd:
        for send, to in ((client.post, "/world/scenarios"), (client.patch, path)):
            reply = send(to, content=json.dumps(body), headers={"content-type": "application/json"})
            assert reply.status_code == 422, reply.text
    for over in (
        {"value": "a\x00b"},
        {"value": "a\udfff"},
        {"qualifiers": {"k\x00": ["v"]}},
        {"qualifiers": {"k": ["\ud800"]}},
        {"valid_from": "0001-01-01T00:00:00+05:00"},
        {"valid_to": "9999"},
    ):
        change = {"action": "add", "statement": {**said, **over}}
        reply = client.put(
            f"{path}/changes",
            content=json.dumps({"changes": [change]}),
            headers={"content-type": "application/json"},
        )
        assert reply.status_code == 422, reply.text
    assert client.get(path).json()["changes"] == []


def test_a_scenario_over_a_limit_shows_nothing_else(factory, clock, monkeypatch) -> None:
    client = _client(factory, clock, _principal())
    _declare_based_in(client)
    berlin = _assert_based(client, "Berlin")
    clock.tick(minutes=1)
    scenario = _scenario(client, {"action": "withdraw", "fact_id": berlin["id"]})
    clock.tick(minutes=1)
    client.post("/world/facts", json={"subject": "Acme", "phrase": "sells", "value": "nails"})
    path = f"/world/scenarios/{scenario['id']}/result"
    assert client.get(path).json()["changed"]["items"]
    monkeypatch.setattr("scf_world.scenarios.MAX_FACTS", 0)
    seen = client.get(path).json()
    assert "more than 0 facts" in seen.pop("refused")
    assert seen.pop("changed")["items"] == []
    assert not any(seen.values())


def test_nothing_in_a_scenario_is_found_outside_it(factory, clock) -> None:
    """A marker in its name, its things and its facts, looked for in every other way in."""
    client = _client(factory, clock, _principal())
    app = client.app
    assert isinstance(app, FastAPI)
    app.dependency_overrides[get_knowledge_service] = lambda: KnowledgeService.from_session_factory(
        factory, None, None
    )
    _declare_based_in(client)
    berlin = _assert_based(client, "Berlin")
    globex = client.post("/world/facts", json={"subject": "Globex", "phrase": "is", "value": "big"})
    clock.tick(minutes=1)
    ids = {"subject_id": berlin["subject_id"], "phrase": "based in", "predicate_key": "based_in"}
    scenario = _scenario(
        client,
        {"action": "add", "statement": {"subject": "Zyx Ltd", "phrase": "buys", "object": "Acme"}},
        {
            "action": "change",
            "fact_id": berlin["id"],
            "statement": {**ids, "value": "Zyx City", "valid_from": "2020"},
        },
        name="Acme and Zyx",
    )
    result = client.get(f"/world/scenarios/{scenario['id']}/result")
    assert result.status_code == 200, result.text
    clock.tick(minutes=1)
    decided = client.post("/world/decisions", json={"title": "x", "fact_ids": [berlin["id"]]})

    def read(path: str) -> str:
        reply = client.get(path)
        assert reply.status_code == 200, f"{path}: {reply.text}"
        return reply.text

    kept = {
        path: read(path)
        for path in (
            "/world/entities",
            "/world/entities?q=zyx",
            f"/world/entities/{berlin['subject_id']}",
            f"/world/entities/{berlin['subject_id']}/changes",
            "/world/facts",
            "/world/conflicts",
            "/world/proposals",
            "/world/links",
            "/observability/audit",
        )
    }
    for text in ("Where is Acme based?", "zyx"):
        brief = client.post("/context/assemble", json={"task": text})
        assert brief.status_code == 200, brief.text
        kept[f"the brief on {text}"] = brief.text.replace(text, "")
    acme = {"entity_id": berlin["subject_id"]}
    asked = {
        "world_search": {"query": "zyx"},
        "world_entity": acme,
        "world_facts": {},
        "world_timeline": acme,
        "world_changes": {},
        "world_conflicts": {},
        "world_decision_drift": {"decision_id": decided.json()["id"]},
        "world_paths": {"from_id": berlin["subject_id"], "to_id": globex.json()["subject_id"]},
        "world_rules": {},
        "world_rule_matches": acme,
        "knowledge_search": {"query": "zyx"},
        "assemble_context": {"task": "Where is Acme based?"},
    }
    with HttpMcpTransport("http://testserver/mcp", client=client) as mcp:
        read_only = {tool.name for tool in mcp.list_tools() if tool.read_only}
        assert {name for name in read_only if name.startswith("world_")} <= set(asked)
        for name, arguments in asked.items():
            kept[name] = json.dumps(mcp.call_tool(name, arguments))
            assert '"isError": true' not in kept[name], kept[name]
    assert [name for name, text in kept.items() if "zyx" in text.lower()] == []
    assert "berlin" in kept["world_facts"].lower(), "and what is a fact is found"
