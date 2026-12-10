"""The world model over SCF's own MCP server, driven by SCF's own MCP client (spec I §5, §8)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.observability.audit import AuditCategory, AuditLog
from scf_api.routers.mcp_server import get_mcp_server_audit_log
from scf_contracts import UserRole
from scf_db.models import User, Workspace, WorldFact, WorldProposal
from scf_mcp.transports.http import HttpMcpTransport

WS = uuid.UUID("00000000-0000-0000-0000-00000000cc01")
WS2 = uuid.UUID("00000000-0000-0000-0000-00000000cc02")
CALLER = uuid.UUID("00000000-0000-0000-0000-00000000cc11")
SENTINEL = "zz-sentinel-argument-zz"
WORLD_TOOLS = {
    "world_search",
    "world_entity",
    "world_facts",
    "world_changes",
    "world_conflicts",
    "world_decision_drift",
    "world_paths",
    "world_rules",
    "world_propose",
}


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    sf: sessionmaker[Session] = sessionmaker(bind=db_engine, expire_on_commit=False, class_=Session)
    with sf() as session:
        session.add_all(
            [Workspace(id=WS, name="Acme", slug="acme"), Workspace(id=WS2, name="Other", slug="o")]
        )
        session.flush()
        session.add(User(id=CALLER, workspace_id=WS, email="caller@test.local"))
        session.commit()
    return sf


@pytest.fixture
def audit() -> AuditLog:
    return AuditLog()


def _client(
    factory: sessionmaker[Session], audit: AuditLog, role: UserRole, ws: uuid.UUID = WS
) -> TestClient:
    app: FastAPI = create_app()

    def _get_db() -> Iterator[Session]:
        with factory() as session:
            yield session

    principal = Principal(
        user_id=CALLER, workspace_id=ws, role=role, auth_method="test", scopes=["*"]
    )
    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_current_principal] = lambda: principal
    app.dependency_overrides[get_mcp_server_audit_log] = lambda: audit
    return TestClient(app)


def _seed(client: TestClient) -> dict:
    resp = client.post(
        "/world/ontology/relations",
        json={"key": "based_in", "label": "based in", "kind": "state", "range_class": "value"},
    )
    assert resp.status_code == 201, resp.text
    resp = client.post(
        "/world/facts",
        json={
            "subject": "Acme",
            "phrase": "based in",
            "predicate_key": "based_in",
            "value": "Berlin",
            "valid_from": "2020",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _mcp(client: TestClient) -> HttpMcpTransport:
    return HttpMcpTransport("http://testserver/mcp", client=client)


def _structured(result: dict) -> dict:
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    return result["structuredContent"]


def test_member_sees_every_world_tool(factory, audit) -> None:
    with _mcp(_client(factory, audit, UserRole.MEMBER)) as mcp:
        names = {tool.name for tool in mcp.list_tools()}
    assert names >= WORLD_TOOLS


def test_viewer_cannot_see_or_call_world_propose(factory, audit) -> None:
    client = _client(factory, audit, UserRole.VIEWER)
    with _mcp(client) as mcp:
        names = {tool.name for tool in mcp.list_tools()}
        assert names >= WORLD_TOOLS - {"world_propose"}
        assert "world_propose" not in names
    reply = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "world_propose",
                "arguments": {"subject": "Acme", "phrase": "is", "value": "x"},
            },
        },
    ).json()
    assert reply["error"]["code"] == -32003
    with factory() as session:
        assert session.scalars(select(WorldProposal)).all() == []


def test_world_facts_returns_the_seeded_fact_with_evidence_fields(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    fact = _seed(client)
    with _mcp(client) as mcp:
        result = mcp.call_tool("world_facts", {"predicate": "based_in"})
        facts = _structured(result)["items"]
        assert [f["value"] for f in facts] == ["Berlin"]
        assert facts[0]["id"] == fact["id"]

        found = _structured(mcp.call_tool("world_search", {"query": "Acme"}))["items"]
        assert found and found[0]["id"] == fact["subject_id"]

        profile = _structured(mcp.call_tool("world_entity", {"entity_id": fact["subject_id"]}))
        assert [f["value"] for f in profile["facts"] if f["predicate_key"] == "based_in"] == [
            "Berlin"
        ]

        past = mcp.call_tool("world_facts", {"predicate": "based_in", "at": "2019-01-01T00:00:00Z"})
        assert _structured(past)["items"] == []


def _say(client: TestClient, subject: str, phrase: str, **rest: object) -> dict:
    resp = client.post("/world/facts", json={"subject": subject, "phrase": phrase, **rest})
    assert resp.status_code == 201, resp.text
    return resp.json()


def _vocabulary(client: TestClient) -> None:
    for path, body in (
        ("classes", {"key": "company", "label": "Company"}),
        (
            "classes",
            {
                "key": "supplier",
                "label": "Supplier",
                "parent_key": "company",
                "disjoint_with": ["company"],
            },
        ),
        (
            "relations",
            {
                "key": "based_in",
                "label": "based in",
                "kind": "state",
                "range_class": "value",
                "functional": True,
            },
        ),
        ("relations", {"key": "supplies", "label": "supplies", "kind": "state"}),
        (
            "relations",
            {
                "key": "part_of",
                "label": "part of",
                "kind": "state",
                "transitive": True,
                "symmetric": True,
                "inverse_functional": True,
                "inverse_of": "supplies",
                "sub_property_of": "supplies",
            },
        ),
    ):
        resp = client.post(f"/world/ontology/{path}", json=body)
        assert resp.status_code == 201, resp.text


def _merge(client: TestClient, survivor: str, merged: str) -> None:
    resp = client.post("/world/merges", json={"survivor_id": survivor, "merged_id": merged})
    assert resp.status_code == 201, resp.text


def test_search_finds_a_merged_thing_once_with_its_names_and_facts(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    _vocabulary(client)
    old = _say(client, "Bolt Traders", "sells", value="bolts")["subject_id"]
    new = _say(client, "Nut House", "sells", value="nuts", subject_type="supplier")["subject_id"]
    _say(client, "Ada", "works for", object="Bolt Traders")
    _merge(client, new, old)
    with _mcp(client) as mcp:
        for query in ("bolt", "nut house"):
            found = _structured(mcp.call_tool("world_search", {"query": query}))
            assert (found["total"], found["next_cursor"]) == (1, None)
            [hit] = found["items"]
            assert hit["id"] == new
            assert hit["names"] == ["Nut House", "Bolt Traders"]
            assert hit["type_key"] == "supplier"
            assert hit["fact_count"] == 3


def test_search_gives_a_page_the_total_and_where_the_next_one_starts(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    for letter in "cabed":
        _say(client, f"Thing {letter}", "is", value="here")
    labels, cursor, pages = [], 0, 0
    with _mcp(client) as mcp:
        while cursor is not None:
            page = _structured(mcp.call_tool("world_search", {"limit": 2, "cursor": cursor}))
            assert page["total"] == 5
            labels += [hit["label"] for hit in page["items"]]
            cursor, pages = page["next_cursor"], pages + 1
    assert labels == [f"Thing {letter}" for letter in "abcde"]
    assert pages == 3


def test_search_lists_a_kind_and_those_with_no_value_for_a_relation(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    _vocabulary(client)

    def thing(label: str, **rest: object) -> str:
        return _say(client, label, "exists", value="yes", **rest)["subject_id"]

    def based_in(label: str, **rest: object) -> None:
        _say(client, label, "based in", predicate_key="based_in", value="Oslo", **rest)

    thing("Placed", subject_type="supplier")
    based_in("Placed")
    thing("Planned", subject_type="supplier")
    based_in("Planned", mood="plan")
    thing("Unplaced", subject_type="supplier")
    thing("Customer", subject_type="company")
    # What a merged thing has, the one it became has too.
    survivor, merged = thing("Joined", subject_type="supplier"), thing("Joined before")
    based_in("Joined before")
    _merge(client, survivor, merged)

    with _mcp(client) as mcp:

        def labels(**args: str) -> list[str]:
            return [h["label"] for h in _structured(mcp.call_tool("world_search", args))["items"]]

        assert labels(type="supplier") == ["Joined", "Placed", "Planned", "Unplaced"]
        assert labels(type="supplier", without="based_in") == ["Planned", "Unplaced"]
        refused = mcp.call_tool("world_search", {"without": "nonsense"})
    assert refused["isError"] is True
    assert refused["structuredContent"]["error"] == "unknown relation key 'nonsense'"


def test_entity_names_its_neighbours_and_follows_merges(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    _vocabulary(client)
    fact = _say(client, "Ada", "works for", object="Old Firm")
    incoming = _say(client, "Grace", "works with", object="Ada")
    firm = _say(client, "New Firm", "exists", value="yes", subject_type="supplier")["subject_id"]
    _merge(client, firm, fact["object_id"])
    with _mcp(client) as mcp:
        profile = _structured(mcp.call_tool("world_entity", {"entity_id": fact["subject_id"]}))
        assert profile["neighbours"] == {
            fact["object_id"]: {"id": firm, "label": "New Firm", "type_key": "supplier"},
            incoming["subject_id"]: {
                "id": incoming["subject_id"],
                "label": "Grace",
                "type_key": None,
            },
        }
        # The merged thing is read as the one it became.
        merged = _structured(mcp.call_tool("world_entity", {"entity_id": fact["object_id"]}))
    assert merged["entity"]["id"] == firm
    assert fact["id"] in [item["id"] for item in merged["object_of"]]


def _walk(path: list[dict]) -> str:
    return " > ".join([path[0]["start"]["label"], *(step["end"]["label"] for step in path)])


def test_paths_are_the_shortest_ones_that_hold_and_never_a_plan(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)

    def link(one: str, other: str, **rest: object) -> dict:
        return _say(client, one, "knows", object=other, **rest)

    first = link("A", "B")
    link("C", "B")  # a path runs along a fact either way
    link("C", "D")
    last = link("D", "E")
    link("A", "X")
    link("X", "C")
    link("A", "E", mood="plan")
    link("A", "D", valid_from="2020", valid_to="2021")
    link("E", "F")
    ids = {"from_id": first["subject_id"], "to_id": last["object_id"]}
    with _mcp(client) as mcp:

        def walks(**args: object) -> tuple[list[str], str | None]:
            found = _structured(mcp.call_tool("world_paths", {**ids, **args}))
            return sorted(_walk(path) for path in found["paths"]), found["limit_hit"]

        assert walks() == (["A > B > C > D > E", "A > X > C > D > E"], None)
        assert walks(limit=1)[1] == "paths"
        assert walks(max_steps=3) == ([], None)
        assert walks(at="2020-06-01T00:00:00Z") == (["A > D > E"], None)

        [path] = _structured(mcp.call_tool("world_paths", {**ids, "at": "2020-06-01T00:00:00Z"}))[
            "paths"
        ]
        assert [fact["fact_id"] for fact in path[1]["facts"]] == [last["id"]]

        far = {"from_id": ids["from_id"], "to_id": link("F", "G")["object_id"]}
        assert _structured(mcp.call_tool("world_paths", far))["paths"] == []
        # A merge joins what it merged.
        _merge(client, last["subject_id"], first["subject_id"])
        assert walks() == (["D > E"], None)
        same = mcp.call_tool("world_paths", {**ids, "to_id": ids["from_id"]})
    assert same["structuredContent"]["error"] == "both ids are the same thing"


@pytest.mark.parametrize(
    ("setting", "value", "hit"), [("MAX_PATH_FACTS", 1, "facts"), ("MAX_PATH_SECONDS", -1, "time")]
)
def test_paths_say_which_limit_they_hit(
    factory, audit, monkeypatch: pytest.MonkeyPatch, setting: str, value: int, hit: str
) -> None:
    monkeypatch.setattr(f"scf_world.service.{setting}", value)
    client = _client(factory, audit, UserRole.MEMBER)
    first = _say(client, "A", "knows", object="B")
    last = _say(client, "B", "knows", object="C")
    with _mcp(client) as mcp:
        found = mcp.call_tool(
            "world_paths", {"from_id": first["subject_id"], "to_id": last["object_id"]}
        )
    assert _structured(found) == {"paths": [], "limit_hit": hit}


def test_rules_lists_the_vocabulary_and_what_it_implies(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    _vocabulary(client)
    with _mcp(client) as mcp:
        rules = _structured(mcp.call_tool("world_rules", {}))
    assert [kind["key"] for kind in rules["kinds"]] == ["company", "supplier"]
    assert [relation["key"] for relation in rules["relations"]] == [
        "based_in",
        "known_as",
        "part_of",
        "supplies",
    ]
    assert [rule["text"] for rule in rules["logic"]] == [
        "Every supplier is a company.",
        "Nothing is both a supplier and a company.",
        "A thing has one value of based_in at a time.",
        "One thing at a time has a given value of part_of.",
        "If A part_of B and B part_of C, then A part_of C.",
        "If A part_of B, then B part_of A.",
        "If A part_of B, then B supplies A.",
        "If A part_of B, then A supplies B.",
    ]


def test_foreign_workspace_ids_look_nonexistent(factory, audit) -> None:
    fact = _seed(_client(factory, audit, UserRole.MEMBER))
    other = _client(factory, audit, UserRole.MEMBER, ws=WS2)
    with _mcp(other) as mcp:
        result = mcp.call_tool("world_entity", {"entity_id": fact["subject_id"]})
    assert result["isError"] is True
    assert result["structuredContent"]["error"] == f"no entity {fact['subject_id']}"


def test_world_propose_creates_a_proposal_marked_mcp_and_no_fact(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    _seed(client)
    with _mcp(client) as mcp:
        result = mcp.call_tool(
            "world_propose",
            {
                "subject": "Acme",
                "phrase": "based in",
                "predicate_key": "based_in",
                "value": "Paris",
                "valid_from": "2024",
                "rationale": "press release",
            },
        )
    proposal = _structured(result)
    assert proposal["status"] == "proposed"
    assert proposal["proposer_kind"] == "mcp"
    with factory() as session:
        values = [f.value for f in session.scalars(select(WorldFact)) if f.predicate_key]
        assert "Paris" not in values


def test_an_agents_proposal_over_mcp_is_recorded_as_an_agents(factory, audit) -> None:
    with _mcp(_client(factory, audit, UserRole.AGENT_RUNNER)) as mcp:
        result = mcp.call_tool(
            "world_propose", {"subject": "Acme", "phrase": "based in", "value": "Paris"}
        )
    assert _structured(result)["proposer_kind"] == "agent"


def test_every_call_is_audited_once_without_its_arguments(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    with _mcp(client) as mcp:
        mcp.call_tool("world_search", {"query": SENTINEL})
        mcp.call_tool("world_conflicts", {})
    entries = audit.query(category=AuditCategory.MCP_CALL)
    assert [e.target for e in entries] == ["world_search", "world_conflicts"]
    assert all(e.payload_hash and len(e.payload_hash) == 64 for e in entries)
    assert SENTINEL not in json.dumps([e.model_dump(mode="json") for e in entries])


def test_decision_drift_over_mcp(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    fact = _seed(client)
    decision = client.post(
        "/world/decisions",
        json={
            "title": "Open the Berlin office",
            "outcome": "approved",
            "fact_ids": [fact["id"]],
            "as_of": datetime.now(UTC).isoformat(),
        },
    )
    assert decision.status_code == 201, decision.text
    resp = client.post(
        f"/world/facts/{fact['id']}/supersede",
        json={
            "subject": "Acme",
            "phrase": "based in",
            "predicate_key": "based_in",
            "value": "Munich",
            "valid_from": "2020",
        },
    )
    assert resp.status_code in (200, 201), resp.text
    with _mcp(client) as mcp:
        drift = _structured(
            mcp.call_tool("world_decision_drift", {"decision_id": decision.json()["id"]})
        )
    assert drift["drifted"] is True
    assert drift["items"][0]["status"] == "superseded"
