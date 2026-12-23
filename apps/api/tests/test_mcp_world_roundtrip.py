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
from scf_api.services.world_service import make_world_service
from scf_contracts import UserRole
from scf_db.models import User, Workspace, WorldFact, WorldProposal
from scf_mcp.transports.http import HttpMcpTransport
from scf_world import SourceKind, StatementInput
from scf_world.ledger import Layer, Statement
from scf_world.rules import RuleDefinition, create_rule
from scf_world.time import Precision, WorldBound

WS = uuid.UUID("00000000-0000-0000-0000-00000000cc01")
WS2 = uuid.UUID("00000000-0000-0000-0000-00000000cc02")
CALLER = uuid.UUID("00000000-0000-0000-0000-00000000cc11")
SENTINEL = "zz-sentinel-argument-zz"
WORLD_TOOLS = {
    "world_search",
    "world_entity",
    "world_facts",
    "world_timeline",
    "world_changes",
    "world_conflicts",
    "world_decision_drift",
    "world_paths",
    "world_rules",
    "world_rule_matches",
    "world_propose",
    "world_remember",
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
        user_id=CALLER, workspace_id=ws, role=role, auth_method="session_jwt", scopes=["*"]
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


def test_viewer_cannot_see_the_write_tools_or_call_world_propose(factory, audit) -> None:
    client = _client(factory, audit, UserRole.VIEWER)
    with _mcp(client) as mcp:
        names = {tool.name for tool in mcp.list_tools()}
        assert names >= WORLD_TOOLS - {"world_propose", "world_remember"}
        assert not names & {"world_propose", "world_remember"}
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


def test_facts_give_a_value_with_its_unit_and_the_words(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    relation = {
        "key": "weighs",
        "label": "weighs",
        "kind": "eternal",
        "range_class": "value",
        "value_type": "amount",
        "value_unit": "kg",
    }
    created = client.post("/world/ontology/relations", json=relation)
    assert created.status_code == 201, created.text
    assert (created.json()["value_type"], created.json()["value_unit"]) == ("amount", "kg")
    wrong = {**relation, "key": "other", "value_type": "number"}
    assert client.post("/world/ontology/relations", json=wrong).status_code == 422

    said = _say(client, "Orion", "weighs", predicate_key="weighs", value="5,500.0 g")
    assert said["value_shown"] == "5.5 kg"
    _say(client, "Orion", "weighs", predicate_key="weighs", value="quite a lot")

    with _mcp(client) as mcp:
        facts = _structured(mcp.call_tool("world_facts", {"predicate": "weighs"}))["items"]
        thing = _structured(mcp.call_tool("world_entity", {"entity_id": said["subject_id"]}))
        relations = _structured(mcp.call_tool("world_rules", {}))["relations"]
    for shown in (facts, thing["facts"]):
        assert {
            (fact["value"], fact["value_shown"], fact["value_norm"]["type"])
            for fact in shown
            if fact["predicate_key"] == "weighs"
        } == {("5,500.0 g", "5.5 kg", "amount"), ("quite a lot", None, "unread")}
    assert {"weighs": "amount"}.items() <= {r["key"]: r["value_type"] for r in relations}.items()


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
        "label",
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


def test_rule_matches_gives_what_a_rule_matches_or_a_things_rules_by_page(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    _vocabulary(client)
    acme, bolt = (
        _claim(client, name, "Berlin", subject_type="supplier")["subject_id"]
        for name in ("Acme", "Bolt")
    )
    with factory() as session:
        for key, op, enabled in (("placed", "is_not_null", True), ("lost", "is_null", False)):
            definition = {
                "class": "company",
                "when": {"conditions": [{"field": "based_in", "op": op}]},
                "then": {"label": key},
            }
            create_rule(
                make_world_service(session),
                WS,
                key=key,
                name=key.title(),
                definition=RuleDefinition.model_validate(definition),
                enabled=enabled,
            )
        session.commit()
    with _mcp(client) as mcp:
        own = _structured(mcp.call_tool("world_rules", {}))["own"]
        assert [(rule["key"], rule["enabled"]) for rule in own] == [
            ("lost", False),
            ("placed", True),
        ]
        pages, cursor = [], 0
        while cursor is not None:
            page = {"rule": "placed", "limit": 1, "cursor": cursor}
            found = _structured(mcp.call_tool("world_rule_matches", page))
            pages.append(found["items"])
            cursor = found["next_cursor"]
        assert {item["thing"]["id"] for [item] in pages} == {acme, bolt}
        assert pages[0][0]["facts"][0]["text"].endswith("based in Berlin")

        mine = _structured(mcp.call_tool("world_rule_matches", {"entity_id": acme}))
        assert [(item["rule"], item["thing"]["label"]) for item in mine["items"]] == [
            ("placed", "Acme")
        ]
        neither = mcp.call_tool("world_rule_matches", {})
        assert neither["isError"] is True


def _claim(client: TestClient, subject: str, value: str, **rest: object) -> dict:
    return _say(client, subject, "based in", predicate_key="based_in", value=value, **rest)


def test_timeline_is_a_things_history_in_date_order(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    _vocabulary(client)
    _claim(client, "Acme", "Paris", valid_from="2022")
    acme = _claim(client, "Acme", "Berlin", valid_from="2018")["subject_id"]
    _say(client, "Acme", "opened", value="Oslo", valid_from="2999")
    _say(client, "Acme", "sells", value="bolts")
    _say(client, "Acme", "moves to", value="Rome", mood="plan", valid_from="2030")
    _say(client, "Acme", "left", value="Cork", valid_to="2016")
    wrong = _say(client, "Acme", "makes", value="jam", valid_from="2019")
    assert (
        client.post(f"/world/facts/{wrong['id']}/retract", json={"reason": "not_true"}).status_code
        == 200
    )
    merged = _say(client, "Acme Holdings", "owned by", object="Ada", valid_from="2012")
    ada = merged["object_id"]
    _merge(client, acme, merged["subject_id"])
    _say(client, "Grace", "runs", object="Acme", valid_from="2021")
    with _mcp(client) as mcp:
        told = _structured(mcp.call_tool("world_timeline", {"entity_id": acme}))
        items = [item for item in told["items"] if item["predicate_key"] != "known_as"]
        assert [(i["phrase"], i["value"], i["state"], i["dated"]) for i in items] == [
            ("owned by", None, "current", True),
            ("left", "Cork", "ended", True),
            ("based in", "Berlin", "ended", True),
            ("makes", "jam", "withdrawn", True),
            ("runs", None, "current", True),
            ("based in", "Paris", "current", True),
            ("moves to", "Rome", "plan", True),
            ("opened", "Oslo", "upcoming", True),
            ("sells", "bolts", "current", False),
        ]
        # Read from a thing merged into it, and from the other end of its facts.
        same = _structured(mcp.call_tool("world_timeline", {"entity_id": merged["subject_id"]}))
        assert same == told
        assert told["things"][ada]["label"] == "Ada"
        assert told["things"][merged["subject_id"]]["label"] == "Acme"
        [owned, *_] = _structured(mcp.call_tool("world_timeline", {"entity_id": ada}))["items"]
        assert owned["id"] == merged["id"]


def test_a_corrected_fact_stays_in_the_timeline_with_its_quote(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    fact = _seed(client)
    with factory() as session:
        make_world_service(session).repository.insert_evidence(
            WS,
            fact_id=uuid.UUID(fact["id"]),
            source_ref="doc:1",
            chunk_index=0,
            quote="Acme sits in Berlin",
            start_offset=0,
            end_offset=19,
            doc_time=None,
            now=datetime.now(UTC),
        )
        session.commit()
    corrected = client.post(
        f"/world/facts/{fact['id']}/supersede",
        json={
            "subject": "Acme",
            "phrase": "based in",
            "predicate_key": "based_in",
            "value": "Munich",
            "valid_from": "2020",
        },
    )
    assert corrected.status_code == 201, corrected.text
    with _mcp(client) as mcp:
        told = _structured(mcp.call_tool("world_timeline", {"entity_id": fact["subject_id"]}))
        [old, new] = [i for i in told["items"] if i["predicate_key"] == "based_in"]
        assert (old["value"], old["state"]) == ("Berlin", "replaced")
        assert (new["value"], new["state"]) == ("Munich", "current")
        assert [quote["quote"] for quote in old["evidence"]] == ["Acme sits in Berlin"]

        changed = _structured(mcp.call_tool("world_changes", {}))["items"]
        gone = next(i for i in changed if i["kind"] == "invalidated")
        assert (gone["old_value"], gone["new_value"]) == ("Berlin", "Munich")
        assert gone["reason"] == "superseded"
        assert gone["fact"]["evidence"][0]["quote"] == "Acme sits in Berlin"
        came = next(i for i in changed if i["fact_id"] == corrected.json()["id"])
        assert (came["kind"], came["old_value"], came["new_value"], came["reason"]) == (
            "asserted",
            "Berlin",
            "Munich",
            None,
        )


def test_known_true_on_is_told_apart_from_since(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    since = _seed(client)
    with factory() as session:
        make_world_service(session).repository.insert_fact(
            WS,
            Statement(
                subject_id=uuid.UUID(since["subject_id"]),
                phrase="led by",
                predicate_key=None,
                object_id=None,
                value="Ada",
                layer=Layer.OPEN,
                known_on=WorldBound(datetime(2026, 4, 14, tzinfo=UTC), Precision.DAY),
            ),
            source_kind=SourceKind.DOCUMENT,
            actor="reader",
            proposal_id=None,
            now=datetime.now(UTC),
        )
        session.commit()
    with _mcp(client) as mcp:
        on_the_day = _structured(
            mcp.call_tool("world_entity", {"entity_id": since["subject_id"], "at": "2026-04-14"})
        )
        before = _structured(
            mcp.call_tool("world_entity", {"entity_id": since["subject_id"], "at": "2026-04-13"})
        )
        listed = _structured(mcp.call_tool("world_facts", {"subject_id": since["subject_id"]}))
    dates = {f["phrase"]: (f["valid_from"], f["known_on"]) for f in on_the_day["facts"]}
    assert dates["based in"][0].startswith("2020-01-01")
    assert dates["based in"][1] is None
    assert dates["led by"][0] is None
    assert dates["led by"][1].startswith("2026-04-14")
    assert on_the_day["unknown"] == []
    assert "led by" not in {f["phrase"] for f in before["facts"]}
    assert [f["phrase"] for f in before["unknown"]] == ["led by"]
    assert {f["phrase"] for f in listed["items"] if f["known_on"]} == {"led by"}


def test_changes_are_the_newest_first_of_one_thing_or_all(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    acme = _say(client, "Acme", "sells", value="bolts")["subject_id"]
    merged = _say(client, "Acme Holdings", "hires", object="Ada")
    _merge(client, acme, merged["subject_id"])
    planned = _say(client, "Grace", "will run", object="Acme", mood="plan")
    _say(client, "Elsewhere", "is", value="far")
    assert (
        client.post(
            f"/world/facts/{planned['id']}/retract", json={"reason": "not_true"}
        ).status_code
        == 200
    )
    with _mcp(client) as mcp:

        def told(**args: object) -> list[tuple]:
            found = _structured(mcp.call_tool("world_changes", args))["items"]
            return [
                (i["kind"], i["fact"]["phrase"], i["old_value"], i["new_value"])
                for i in found
                if i["fact"]["phrase"] != "known as"
            ]

        about_acme = [
            ("invalidated", "will run", "Acme", None),
            ("asserted", "will run", None, "Acme"),
            ("asserted", "hires", None, "Ada"),
            ("asserted", "sells", None, "bolts"),
        ]
        assert told(entity_id=acme) == about_acme
        assert told(entity_id=merged["subject_id"]) == about_acme
        assert told(entity_id=merged["object_id"]) == [about_acme[2]]
        everything = told()
        assert everything == [about_acme[0], ("asserted", "is", None, "far"), *about_acme[1:]]
        # A plan reads as one.
        found = _structured(mcp.call_tool("world_changes", {"entity_id": acme}))
        assert [i["fact"]["mood"] for i in found["items"][:2]] == ["plan", "plan"]
        assert found["things"][planned["subject_id"]]["label"] == "Grace"
        since = found["items"][0]["occurred_at"]
        assert told(since=since) == [about_acme[0]]
        assert told(until=since) == everything[1:]


def test_the_list_tools_give_every_fact_once_page_by_page(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    with factory() as session:
        service = make_world_service(session)
        for number in range(250):
            fact = service.assert_input(
                WS,
                StatementInput(phrase="noted", subject_name="Acme", value=f"note {number}"),
                source_kind=SourceKind.PERSON,
                actor="u",
            ).fact
        session.commit()
    expected = sorted(f"note {number}" for number in range(250))
    entity_id = str(fact.subject_id)
    with _mcp(client) as mcp:
        for tool, args in (
            ("world_facts", {"subject_id": entity_id}),
            ("world_timeline", {"entity_id": entity_id}),
            ("world_changes", {"entity_id": entity_id}),
            ("world_changes", {}),
        ):
            values, cursor, pages = [], 0, 0
            while cursor is not None:
                page = _structured(mcp.call_tool(tool, {**args, "limit": 100, "cursor": cursor}))
                values += [item.get("value") or item["fact"]["value"] for item in page["items"]]
                cursor, pages = page["next_cursor"], pages + 1
            assert sorted(v for v in values if v != "Acme") == expected, tool
            assert pages == 3


def test_a_worked_out_fact_says_which_rule_made_it_and_from_what(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    resp = client.post(
        "/world/ontology/relations",
        json={"key": "part_of", "label": "part of", "kind": "state", "transitive": True},
    )
    assert resp.status_code == 201, resp.text
    first = _say(client, "Wheel", "is part of", predicate_key="part_of", object="Axle")
    second = _say(client, "Axle", "belongs to", predicate_key="part_of", object="Cart")
    assert client.post("/world/derive").json()["created"] == 1
    why = {
        "rule": "transitive",
        "premises": [
            {
                "fact_id": first["id"],
                "subject_id": first["subject_id"],
                "text": "Wheel is part of Axle",
            },
            {
                "fact_id": second["id"],
                "subject_id": second["subject_id"],
                "text": "Axle belongs to Cart",
            },
        ],
    }
    wheel = {"entity_id": first["subject_id"]}
    with _mcp(client) as mcp:

        def facts(tool: str, args: dict, key: str = "items") -> dict[str, dict]:
            found = _structured(mcp.call_tool(tool, args))[key]
            return {f["id"]: f for f in (i.get("fact", i) for i in found)}

        [(worked_out, fact)] = facts("world_facts", {"layer": "derived"}).items()
        assert fact["why"] == why
        for found in (
            facts("world_entity", wheel, "facts"),
            facts("world_timeline", wheel),
            facts("world_changes", wheel),
        ):
            assert found[worked_out]["why"] == why
            assert found[first["id"]]["why"] is None

    assert client.get(f"/world/facts/{worked_out}/why").json() == why
    stated = client.get(f"/world/facts/{first['id']}/why").json()
    assert stated == {"rule": None, "premises": []}
    other = _client(factory, audit, UserRole.MEMBER, ws=WS2)
    assert other.get(f"/world/facts/{worked_out}/why").status_code == 404


def test_a_plan_is_marked_as_one_wherever_it_shows(factory, audit) -> None:
    client = _client(factory, audit, UserRole.MEMBER)
    fact = _say(client, "Acme", "moves to", object="Rome", mood="plan")
    thing = {"entity_id": fact["subject_id"]}
    with _mcp(client) as mcp:
        for tool, args, key in (
            ("world_facts", {"subject_id": fact["subject_id"]}, "items"),
            ("world_entity", thing, "facts"),
            ("world_entity", {"entity_id": fact["object_id"]}, "object_of"),
            ("world_timeline", thing, "items"),
            ("world_changes", thing, "items"),
            ("world_changes", {}, "items"),
        ):
            found = [i.get("fact", i) for i in _structured(mcp.call_tool(tool, args))[key]]
            [planned] = [f for f in found if f["id"] == fact["id"]]
            assert planned["mood"] == "plan", tool


def test_no_list_tool_shows_another_workspaces_facts(factory, audit) -> None:
    fact = _seed(_client(factory, audit, UserRole.MEMBER))
    with _mcp(_client(factory, audit, UserRole.MEMBER, ws=WS2)) as mcp:
        assert _structured(mcp.call_tool("world_facts", {}))["items"] == []
        assert _structured(mcp.call_tool("world_changes", {}))["items"] == []
        for tool in ("world_timeline", "world_changes"):
            refused = mcp.call_tool(tool, {"entity_id": fact["subject_id"]})
            assert refused["structuredContent"]["error"] == f"no entity {fact['subject_id']}"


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
