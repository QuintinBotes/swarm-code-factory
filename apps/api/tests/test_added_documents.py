"""Adding documents and statements by hand, the library, and ``world_remember`` (#777)."""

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
from scf_api.observability.audit import AuditLog as McpAuditLog
from scf_api.routers import knowledge as knowledge_router
from scf_api.routers.mcp_server import get_mcp_server_audit_log
from scf_api.services.remember_service import resolve_upkeep_reader
from scf_api.services.world_service import make_world_service
from scf_contracts import ModelRequest, ModelResponse, TokenUsage, UserRole
from scf_db.models import (
    AuditLog,
    CostEvent,
    KnowledgeSource,
    KnowledgeUpload,
    User,
    Workspace,
    WorldDocument,
    WorldEvidence,
    WorldFact,
    WorldProposal,
)
from scf_world import SourceKind, StatementInput
from scf_world.removal import plan_removal, remove_fact
from scf_world.uploads import refuse_upload

WS = uuid.UUID("00000000-0000-0000-0000-00000000dd01")
CALLER = uuid.UUID("00000000-0000-0000-0000-00000000dd11")
NOTE = "# Billing\n\nAcme runs the billing service.\n"
SENTENCE = "Acme runs the billing service since 2024."


def _statement(**changes: object) -> dict[str, object]:
    return {
        "quote": "Acme runs the billing service",
        "subject": "Acme",
        "phrase": "runs",
        "object": "the billing service",
        "object_kind": "described",
        **changes,
    }


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    sf: sessionmaker[Session] = sessionmaker(bind=db_engine, expire_on_commit=False, class_=Session)
    with sf() as session:
        session.add(Workspace(id=WS, name="Acme", slug="acme"))
        session.flush()
        session.add(User(id=CALLER, workspace_id=WS, email="caller@test.local"))
        session.commit()
    return sf


@pytest.fixture
def indexed(monkeypatch: pytest.MonkeyPatch) -> list[None]:
    """One entry for each time the worker was asked to index."""
    asked: list[None] = []
    monkeypatch.setattr(knowledge_router, "enqueue_document_index", lambda: asked.append(None))
    return asked


def _client(
    factory: sessionmaker[Session], role: UserRole = UserRole.MEMBER, *, agent: bool = False
) -> TestClient:
    app: FastAPI = create_app()

    def _get_db() -> Iterator[Session]:
        with factory() as session:
            yield session

    principal = Principal(
        user_id=CALLER,
        workspace_id=WS,
        role=role,
        auth_method="session_jwt",
        scopes=["*"],
        agent=agent,
    )
    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_current_principal] = lambda: principal
    app.dependency_overrides[get_mcp_server_audit_log] = lambda: McpAuditLog()
    app.dependency_overrides[knowledge_router.get_knowledge_session_factory] = lambda: factory
    return TestClient(app)


def _add(client: TestClient, text: str = NOTE, **body: object) -> dict:
    resp = client.post("/knowledge/documents", json={"text": text, **body})
    assert resp.status_code == 202, resp.text
    return resp.json()


def _file(client: TestClient, name: str, body: bytes, **params: str):
    return client.post("/knowledge/documents/file", params={"name": name, **params}, content=body)


def _count(factory: sessionmaker[Session], model: type) -> int:
    with factory() as session:
        return len(session.scalars(select(model)).all())


# --- adding -------------------------------------------------------------------- #


def test_text_is_added_once_and_kept_with_who_added_it(factory, indexed) -> None:
    client = _client(factory)
    first = _add(client)
    again = _add(client)

    assert (first["created"], again["created"]) == (True, False)
    assert first["document"]["id"] == again["document"]["id"]
    assert first["document"]["title"] == "Billing"
    # Reading is off until an admin sets a limit, and search waits for the worker.
    assert (first["document"]["status"], first["document"]["index_state"]) == ("unread", "pending")
    assert len(indexed) == 1
    with factory() as session:
        [row] = session.scalars(select(WorldDocument))
        [source] = session.scalars(select(KnowledgeSource))
        [entry] = session.scalars(select(AuditLog))
    assert (row.added_by, row.knowledge_source_id) == (str(CALLER), source.id)
    assert (entry.action, entry.target_id) == ("world.document_added", row.id)
    assert "billing" not in json.dumps(entry.details).lower()
    got = client.get(f"/world/documents/{row.id}").json()
    assert got["text"] == NOTE.strip()


def test_other_text_under_one_name_is_a_new_version(factory, indexed) -> None:
    client = _client(factory)
    one = _add(client, client_ref="CLAUDE.md")
    two = _add(client, NOTE + "\nIt is new.", client_ref="CLAUDE.md")
    same = _add(client, NOTE + "\nIt is new.", client_ref="CLAUDE.md")
    assert [d["document"]["version"] for d in (one, two, same)] == [1, 2, 2]
    # A name that a caller chose never becomes a path: some paths mean something to SCF.
    assert "CLAUDE" not in two["document"]["path"]

    url = f"/world/documents/{two['document']['id']}"
    assert client.get(f"{url}/versions").json()["items"][0]["version"] == 2


def test_a_document_is_read_when_its_source_is_switched_on(factory, indexed) -> None:
    client = _client(factory, UserRole.ADMIN)
    before = _add(client)["document"]
    source = before["knowledge_source_id"]
    resp = client.put(f"/knowledge/sources/{source}/reading", json={"pages_per_day": 10})
    assert resp.status_code == 200, resp.text
    after = _add(client, "Another note about Acme.")["document"]
    assert after["status"] == "pending"
    assert client.get(f"/world/documents/{before['id']}").json()["status"] == "pending"


def test_a_file_is_added_by_what_is_in_it(factory, indexed) -> None:
    client = _client(factory)
    page = (
        b"<html><head><title>Runbook</title></head><body><h1>Restart</h1>"
        b"<script>steal()</script><p onclick='steal()'>Press the button.</p></body></html>"
    )
    html = _file(client, "x.html", page)
    assert html.status_code == 202, html.text
    assert html.json()["document"]["title"] == "Runbook"
    wide = _file(client, "wide.txt", "Zoë knows".encode("utf-16"))
    assert _file(client, "prices.csv", b"Part;Price\nHull;12\n").status_code == 202
    assert wide.status_code == 202, wide.text
    assert wide.json()["document"]["title"] == "wide.txt"
    with factory() as session:
        texts = {row.title: row.text for row in session.scalars(select(WorldDocument))}
    assert texts == {
        "Runbook": "# Restart\n\nPress the button.",
        "wide.txt": "Zoë knows",
        "prices.csv": "| Part | Price |\n| --- | --- |\n| Hull | 12 |",
    }


@pytest.mark.parametrize(
    ("name", "body", "status"),
    [
        ("a.docx", b"PK\x03\x04", 503),  # there is no file reader here
        ("a.exe", b"MZ", 415),
        ("a", b"text", 415),
        ("a.txt", b"%PDF-1.7 text", 415),
        ("a.txt", b"\x00\x01\x02\xff\xfe\x00", 415),
        ("a.txt", b"x" * 1_000_001, 413),
        ("a.txt", b"x" * 9_000_000, 413),
        ("a.txt", b"  \n ", 422),
        ("a.html", b"<script>only()</script>", 422),
        ("a.html", b"<p " + b"a " * 200_000 + b">text", 422),
        ("a.html", b"<div>" * 300 + b"text", 422),
        # small enough as a page, but not as the text it becomes
        ("a.html", b"<ul><li>" * 100 + b"x<br>" * 180_000, 413),
    ],
)
def test_a_file_that_cannot_be_kept_is_refused(factory, indexed, name, body, status) -> None:
    resp = _file(_client(factory), name, body)
    assert resp.status_code == status, resp.text
    assert (_count(factory, WorldDocument), indexed) == (0, [])


def test_a_pdf_is_kept_for_the_reader_and_can_be_tried_again(factory, indexed, monkeypatch) -> None:
    monkeypatch.setenv("SCF_FILE_READER_URL", "http://file-reader:8090")
    client = _client(factory)
    big = b"%PDF-" + b"0" * 9_000_000  # more than any text may be
    added = _file(client, "Plan.pdf", big)
    assert added.status_code == 202, added.text
    document = added.json()["document"]
    assert (document["title"], document["index_state"]) == ("Plan.pdf", "pending")
    assert _count(factory, KnowledgeUpload) == 10
    assert len(indexed) == 1
    page = client.get(f"/world/documents/{document['id']}").json()
    assert page["text"] is None

    retry = f"/knowledge/documents/{document['id']}/retry"
    assert client.post(retry).status_code == 409  # it did not fail
    with factory() as session:
        refuse_upload(session, uuid.UUID(document["id"]), "it is locked with a password")
        session.commit()
    assert _client(factory, agent=True).post(retry).status_code == 403
    again = client.post(retry)
    assert (again.status_code, again.json()["index_state"]) == (200, "pending")
    assert len(indexed) == 2

    for name, body, status in (
        ("a.pdf", b"PK\x03\x04", 415),
        ("a.docm", b"PK\x03\x04", 415),
        ("a.pdf", b"%PDF-" + b"0" * 25_000_000, 413),
    ):
        assert _file(client, name, body).status_code == status
    assert _file(client, "a.exe", b"MZ").json()["detail"].endswith(".pdf, .docx, .pptx, .xlsx")
    assert _count(factory, WorldDocument) == 1


def test_a_picture_is_added_only_where_scans_are_read(factory, indexed, monkeypatch) -> None:
    monkeypatch.setenv("SCF_FILE_READER_URL", "http://file-reader:8090")
    client = _client(factory, UserRole.ADMIN)
    png = b"\x89PNG\r\n\x1a\n"
    refused = _file(client, "letter.png", png)
    assert refused.status_code == 415
    assert "an admin can switch that on" in refused.json()["detail"]
    source = _add(client)["document"]["knowledge_source_id"]
    url = f"/knowledge/sources/{source}/reading"
    assert client.put(url, json={"pages_per_day": 5, "read_scans": True}).status_code == 200
    assert _file(client, "letter.png", png).status_code == 202
    assert _file(client, "letter.jpg", png).status_code == 415  # not what its ending says


def test_a_recording_is_added_only_where_recordings_are_written_out(
    factory, indexed, monkeypatch
) -> None:
    monkeypatch.setenv("SCF_FILE_READER_URL", "http://file-reader:8090")
    client = _client(factory, UserRole.ADMIN)
    source = _add(client)["document"]["knowledge_source_id"]
    url = f"/knowledge/sources/{source}/reading"
    assert client.put(url, json={"pages_per_day": 5, "read_scans": True}).status_code == 200
    refused = _file(client, "call.mp3", b"ID3")
    assert (refused.status_code, "recordings are not read" in refused.text) == (415, True)
    on = client.put(url, json={"pages_per_day": 5, "read_recordings": True}).json()
    assert (on["read_scans"], on["read_recordings"]) == (True, True)
    large = b"ID3" + bytes(26_000_000)
    assert _file(client, "call.mp3", large).status_code == 202
    assert _file(client, "plan.pdf", b"%PDF-" + large).status_code == 413
    assert _file(client, "call.wav", b"ID3").status_code == 415  # not what its ending says
    assert _file(client, "call.mp3", b"ID3" + bytes(100_000_000)).status_code == 413


def test_text_too_large_or_not_storable_is_refused(factory, indexed) -> None:
    client = _client(factory)
    for text, status in (("x" * 1_000_001, 413), ("a\0b", 422), (" \n", 422)):
        assert client.post("/knowledge/documents", json={"text": text}).status_code == status
    for text, status in (("<ul><li>" * 100 + "x<br>" * 180_000, 413), ("<div>" * 300 + "x", 422)):
        page = {"text": text, "format": "html"}
        assert client.post("/knowledge/documents", json=page).status_code == status


def test_a_document_that_was_deleted_is_not_added_again(factory, indexed) -> None:
    client = _client(factory)
    added = _add(client, client_ref="note")["document"]
    with factory() as session:
        for row in session.scalars(select(WorldDocument)):
            row.deleted_at = row.created_at
        session.commit()
    resp = client.post("/knowledge/documents", json={"text": "Other", "client_ref": "note"})
    assert resp.status_code == 409, resp.text
    url = f"/knowledge/documents/{added['id']}/statements"
    assert client.post(url, json={"statements": [_statement()]}).status_code == 409


def test_agents_and_viewers_add_nothing(factory, indexed) -> None:
    document = _add(_client(factory))["document"]["id"]
    for client in (_client(factory, agent=True), _client(factory, UserRole.VIEWER)):
        answers = [
            client.post("/knowledge/documents", json={"text": "x"}),
            _file(client, "a.txt", b"x"),
            client.post(
                f"/knowledge/documents/{document}/statements", json={"statements": [_statement()]}
            ),
        ]
        assert [answer.status_code for answer in answers] == [403] * 3
    assert _count(factory, WorldFact) == 0


# --- statements ---------------------------------------------------------------- #


def test_500_statements_with_3_bad_ones_keep_497(factory, indexed) -> None:
    client = _client(factory)
    lines = [f"Server {n} runs service {n}." for n in range(500)]
    document = _add(client, "\n".join(lines))["document"]["id"]
    items: list[object] = [
        {
            "quote": f"Server {n} runs service {n}",
            "subject": f"Server {n}",
            "phrase": "runs",
            "value": f"service {n}",
        }
        for n in range(500)
    ]
    items[3] = {**items[3], "quote": "Server 3 stops"}  # type: ignore[dict-item]
    items[4] = "nonsense"
    items[5] = {**items[5], "phrase": "a\0b"}  # type: ignore[dict-item]
    url = f"/knowledge/documents/{document}/statements"

    results = client.post(url, json={"statements": items}).json()["items"]
    assert len(results) == 500
    assert {n for n, one in enumerate(results) if one["status"] == "refused"} == {3, 4, 5}
    assert results[3]["reason"] == "the quote is not in the document, word for word"
    assert all(one["fact_id"] for one in results if one["status"] == "recorded")

    again = client.post(url, json={"statements": items[:3]}).json()["items"]
    assert [one["status"] for one in again] == ["known"] * 3
    assert [one["fact_id"] for one in again] == [one["fact_id"] for one in results[:3]]
    too_many = client.post(url, json={"statements": [*items, items[0]]})
    assert too_many.status_code == 422

    facts = client.get("/world/facts", params={"limit": 500, "offset": 500}).json()["items"]
    facts += client.get("/world/facts", params={"limit": 500}).json()["items"]
    [quote] = next(f for f in facts if f["value"] == "service 0")["evidence"]
    assert (quote["quote"], quote["document_id"]) == ("Server 0 runs service 0", document)


def test_statements_go_to_the_newest_version_only(factory, indexed) -> None:
    client = _client(factory)
    old = _add(client, client_ref="n")["document"]["id"]
    new = _add(client, NOTE + "\nMore.", client_ref="n")["document"]["id"]
    body = {"statements": [_statement()]}
    assert client.post(f"/knowledge/documents/{old}/statements", json=body).status_code == 409
    [result] = client.post(f"/knowledge/documents/{new}/statements", json=body).json()["items"]
    assert result["status"] == "recorded"
    # A version that no longer says it withdraws it, with nothing switched on to read it.
    _add(client, "# Billing\n\nNobody knows.", client_ref="n")
    facts = client.get("/world/facts").json()["items"]
    assert "runs" not in [fact["phrase"] for fact in facts]


# --- the library --------------------------------------------------------------- #


def test_the_library_filters_by_kind_and_name_and_pages(factory, indexed) -> None:
    client = _client(factory)
    for n in range(5):
        _add(client, f"Note number {n}", title=f"Note {n}")
    _add(client, "Something else", title="100% done")

    def page(**params: object) -> dict:
        return client.get("/world/documents", params={"latest": True, **params}).json()

    first = page(limit=4)
    rest = page(limit=4, offset=first["next_cursor"])
    assert (len(first["items"]), len(rest["items"]), rest["next_cursor"]) == (4, 2, None)
    assert {d["title"] for d in page(q="note")["items"]} == {f"Note {n}" for n in range(5)}
    assert [d["title"] for d in page(q="%")["items"]] == ["100% done"]
    assert len(page(kind="document")["items"]) == 6
    assert page(kind="repo")["items"] == []


# --- remembering --------------------------------------------------------------- #


class Reader:
    def __init__(self, *statements: dict[str, object]) -> None:
        self.reply = json.dumps({"statements": list(statements)})
        self.requests: list[ModelRequest] = []

    def __call__(self, workspace_id: uuid.UUID):
        assert workspace_id == WS
        return self, "cheap-model", "anthropic"

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return ModelResponse(
            content=self.reply, usage=TokenUsage(input_tokens=300, output_tokens=100)
        )


def _remember(client: TestClient, sentence: str = SENTENCE) -> dict:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "world_remember", "arguments": {"sentence": sentence}},
    }
    return client.post("/mcp", json=body).json()["result"]


def _with_reader(factory: sessionmaker[Session], reader: Reader, *, agent: bool) -> TestClient:
    client = _client(factory, agent=agent)
    client.app.dependency_overrides[resolve_upkeep_reader] = reader
    return client


def test_remembering_is_off_until_an_admin_sets_a_limit(factory) -> None:
    reader = Reader(_statement())
    client = _with_reader(factory, reader, agent=False)
    result = _remember(client)
    assert result["isError"] is True
    assert "this is off" in result["content"][0]["text"]
    assert (reader.requests, _count(factory, WorldDocument)) == ([], 0)

    assert client.get("/world/settings/upkeep").json() == {"calls_per_day": 0}
    assert client.put("/world/settings/upkeep", json={"calls_per_day": 1}).status_code == 403
    admin = _client(factory, UserRole.ADMIN)
    assert admin.put("/world/settings/upkeep", json={"calls_per_day": -1}).status_code == 422
    assert admin.put("/world/settings/upkeep", json={"calls_per_day": 1}).status_code == 200
    assert client.get("/world/settings/upkeep").json() == {"calls_per_day": 1}

    assert _remember(client)["isError"] is False
    over = _remember(client, "Acme runs the billing service in Oslo.")
    assert over["isError"] is True
    assert "today's limit" in over["content"][0]["text"]
    assert len(reader.requests) == 1


def test_a_sentence_makes_suggestions_that_quote_it_and_no_fact(factory) -> None:
    _client(factory, UserRole.ADMIN).put("/world/settings/upkeep", json={"calls_per_day": 9})
    invented = _statement(quote="Acme sold the billing service")
    reader = Reader(_statement(), invented)
    client = _with_reader(factory, reader, agent=True)

    said = _remember(client)["structuredContent"]
    [proposal] = said["proposals"]
    assert "Acme runs the billing service" in proposal["rationale"]
    assert (_count(factory, WorldFact), _count(factory, WorldEvidence)) == (0, 0)
    assert _count(factory, CostEvent) == 1
    with factory() as session:
        document = session.get_one(WorldDocument, uuid.UUID(said["document_id"]))
    assert (document.text, document.status, document.index_state) == (SENTENCE, "done", None)
    assert reader.requests[0].tools in (None, [])

    # Said again, it costs nothing and suggests nothing twice.
    again = _remember(client)["structuredContent"]
    assert again == {"document_id": said["document_id"], "proposals": []}
    assert len(reader.requests) == 1
    assert _count(factory, WorldProposal) == 1

    decided = _client(factory, UserRole.ADMIN).post(
        f"/world/proposals/{proposal['id']}/decision", json={"accept": True}
    )
    assert decided.status_code == 200, decided.text
    with factory() as session:
        [evidence] = session.scalars(select(WorldEvidence))
    assert (evidence.quote, evidence.document_id) == ("Acme runs the billing service", document.id)


def test_what_is_removed_while_the_model_reads_is_not_kept(factory) -> None:
    _client(factory, UserRole.ADMIN).put("/world/settings/upkeep", json={"calls_per_day": 9})
    with factory() as session:
        world = make_world_service(session)
        said_before = StatementInput(phrase="runs", subject_name="Acme", value="billing")
        fact_id = world.assert_input(
            WS, said_before, source_kind=SourceKind.PERSON, actor="u1"
        ).fact.id
        world.repository.insert_evidence(
            WS,
            fact_id=fact_id,
            source_ref="notes/acme.md",
            chunk_index=0,
            quote="Acme runs the billing service",
            start_offset=0,
            end_offset=29,
            doc_time=None,
            now=datetime.now(UTC),
        )
        session.commit()

    class Removing(Reader):
        def complete(self, request: ModelRequest) -> ModelResponse:
            with factory() as session:
                world = make_world_service(session)
                digest = plan_removal(world, WS, fact_id).digest
                remove_fact(world, WS, fact_id, digest=digest, reason_kind="other", actor="user:a")
                session.commit()
            return super().complete(request)

    said = _remember(_with_reader(factory, Removing(_statement()), agent=True))["structuredContent"]

    assert said["proposals"] == []
    with factory() as session:
        [document] = session.scalars(select(WorldDocument))
        assert "Acme runs the billing service" not in document.text
