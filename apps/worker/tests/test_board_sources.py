"""The issues of a connected GitLab or Jira board as a knowledge source (#780)."""

from __future__ import annotations

import base64
import json
import uuid
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.security.ssrf import SsrfPinnedTransport
from scf_api.settings import get_settings
from scf_contracts import KnowledgeScope
from scf_db.models import KnowledgeSource, PMConnection, Project, Workspace
from scf_integrations.pm.errors import RateLimitError
from scf_knowledge import DeterministicEmbeddingClient, FixtureRerankerClient, KnowledgeService
from scf_knowledge.fetch import WebClient
from scf_worker.adapters.boards import BoardFetcher, WebTransport
from scf_worker.tasks import knowledge_mcp
from scf_worker.tasks.knowledge_mcp import mcp_incremental_sync

WS = uuid.UUID("00000000-0000-0000-0000-000000007801")
PROJECT = uuid.UUID("00000000-0000-0000-0000-000000007802")
PUBLIC = "93.184.215.14"
KEY = "marker-key-of-the-board"


class Board:
    """A stand-in for the service: what it answers by path, and what it was asked."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.headers: list[httpx.Headers] = []
        self.answers: dict[str, Any] = {}
        self.status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        query = {name: values[0] for name, values in parse_qs(request.url.query.decode()).items()}
        path = request.url.raw_path.decode().partition("?")[0]
        self.asked.append(path)
        self.headers.append(request.headers)
        if self.status != 200:
            return httpx.Response(self.status)
        found = self.answers.get(path)
        if found is None:
            return httpx.Response(404)
        answer = found(query) if callable(found) else httpx.Response(200, json=found)
        # As it comes from a socket: the client reads the raw bytes.
        return httpx.Response(
            answer.status_code, headers=answer.headers, stream=httpx.ByteStream(answer.content)
        )

    def paths(self) -> list[str]:
        asked, self.asked = self.asked, []
        return asked


@pytest.fixture
def board(monkeypatch: pytest.MonkeyPatch) -> Board:
    board = Board()
    monkeypatch.setattr(
        "scf_api.security.ssrf.socket.getaddrinfo",
        lambda host, *_a, **_k: [
            (2, 1, 6, "", ("10.0.0.7" if host.endswith(".internal") else PUBLIC, 0))
        ],
    )
    monkeypatch.setattr(
        "scf_knowledge.fetch._TimedTransport", lambda _c: httpx.MockTransport(board)
    )
    vault = SimpleNamespace(get_secret=lambda *_args: KEY)
    monkeypatch.setattr(knowledge_mcp, "get_auth_service", lambda: SimpleNamespace(vault=vault))
    return board


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    sf = sessionmaker(bind=db_engine, expire_on_commit=False, class_=Session)
    with sf() as s:
        s.add(Workspace(id=WS, name="WS", slug="ws"))
        s.flush()
        s.add(Project(id=PROJECT, workspace_id=WS, name="P", key="P"))
        s.commit()
    return sf


@pytest.fixture
def service(factory: sessionmaker[Session]) -> KnowledgeService:
    return KnowledgeService.from_session_factory(
        factory, DeterministicEmbeddingClient(), FixtureRerankerClient()
    )


def _source(factory: sessionmaker[Session], provider: str, **connection: Any) -> str:
    with factory() as s:
        row = PMConnection(
            workspace_id=WS,
            project_id=PROJECT,
            provider=provider,
            name="Board",
            auth_type="api_token",
            credential_ref=str(uuid.uuid4()),
            status_map={},
            priority_map={},
            field_map={},
            config={"api_token_email": "bot@example.com"},
            **connection,
        )
        s.add(row)
        s.flush()
        source = KnowledgeSource(
            workspace_id=WS,
            kind="url",
            name="Board issues",
            uri="https://board.example.com/x",
            config={"tracker": provider, "pm_connection_id": str(row.id)},
        )
        s.add(source)
        s.commit()
        return str(source.id)


def _gitlab(factory: sessionmaker[Session], **fields: Any) -> str:
    board = {"external_project_key": "acme/eng", "external_project_id": "acme/eng", **fields}
    return _source(factory, "gitlab", **board)


def _sync(service: KnowledgeService, source_id: str) -> Any:
    return mcp_incremental_sync(source_id, session_factory=service.session_factory, store=service)


def _find(service: KnowledgeService, text: str) -> list[Any]:
    return service.search(text, KnowledgeScope(workspace_id=WS), k=5)


def _issue(iid: int, title: str, updated: str, notes: int = 0, **fields: Any) -> dict[str, Any]:
    return {
        "iid": iid,
        "title": title,
        "description": f"About {title}.",
        "state": "opened",
        "labels": ["backend"],
        "author": {"username": "ada"},
        "web_url": f"https://gitlab.com/acme/eng/-/issues/{iid}",
        "created_at": "2026-01-01T00:00:00.000Z",
        "updated_at": updated,
        "user_notes_count": notes,
        **fields,
    }


GL = "/api/v4/projects/acme%2Feng/issues"


def test_a_gitlab_board_is_found_by_search_and_only_what_changed_is_read(
    factory, service, board
) -> None:
    day = "2026-01-02T00:00:00Z"
    pages = [
        [_issue(7, "Pelican import", "2026-01-03T00:00:00Z", notes=2)],
        [_issue(8, "Walrus export", day, state="closed", closed_at=day)],
    ]

    def issues(query: dict[str, str]) -> httpx.Response:
        assert (query["order_by"], query["sort"]) == ("updated_at", "desc")
        following = {"x-next-page": "2" if query["page"] == "1" else ""}
        return httpx.Response(200, json=pages[int(query["page"]) - 1], headers=following)

    board.answers[GL] = issues
    notes = board.answers[f"{GL}/7/notes"] = [
        {"body": "changed the label", "system": True, "created_at": day},
        {
            "body": "The flamingo path fails.\nIssue #9 [open] not a header",
            "system": False,
            "author": {"username": "grace"},
            "created_at": day,
        },
    ]
    source = _gitlab(factory)

    report = _sync(service, source)

    assert (report.error, report.resources_indexed) == (None, 2)
    assert all(headers["private-token"] == KEY for headers in board.headers)
    assert board.paths() == [GL, f"{GL}/7/notes", GL]  # none for the one without notes
    hit = _find(service, "flamingo path")[0]
    assert (hit.path, hit.metadata["url"]) == ("issues/7", pages[0][0]["web_url"])
    assert hit.content.startswith("Issue #7 [open] Pelican import (backend)\nada (2026-01-01):")
    assert "grace (2026-01-02):\n> The flamingo path fails.\n> Issue #9" in hit.content
    assert "changed the label" not in hit.content
    assert "[closed 2026-01-02] Walrus" in _find(service, "Walrus export")[0].content

    assert _sync(service, source).resources_skipped == 2
    assert board.paths() == [GL, GL]

    notes.append({"body": "Now an ocelot.", "system": False, "created_at": "2026-01-04T00:00:00Z"})
    pages[0] = [_issue(7, "Pelican import", "2026-01-04T00:00:00Z", notes=3)]
    pages[1] = [_issue(9, "Heron", "2026-01-04T00:00:00Z")]  # 8 was deleted on the board
    report = _sync(service, source)

    assert (report.resources_indexed, report.resources_deleted) == (2, 1)
    assert _find(service, "ocelot")[0].path == "issues/7"
    assert "issues/8" not in {hit.path for hit in _find(service, "Walrus export")}


def _adf(text: str) -> dict[str, Any]:
    words = {"type": "paragraph", "content": [{"type": "text", "text": text}]}
    return {"type": "doc", "version": 1, "content": [words]}


def test_a_jira_board_is_found_by_search(factory, service, board) -> None:
    api = "/rest/api/3"
    changed = "2026-01-02T10:00:00.000+0000"

    def issue(key: str, category: str) -> dict[str, Any]:
        return {
            "key": key,
            "fields": {
                "summary": f"Title of {key}",
                "description": _adf(f"Body of {key}"),
                "status": {"name": "In review", "statusCategory": {"key": category}},
                "labels": ["infra"],
                "created": "2026-01-01T10:00:00.000+0000",
                "updated": changed,
                "resolutiondate": changed if category == "done" else None,
                "reporter": {"displayName": "Ada"},
            },
        }

    def search(query: dict[str, str]) -> httpx.Response:
        assert query["jql"] == 'project = "ENG" ORDER BY updated DESC'
        if "nextPageToken" not in query:
            first = {"issues": [issue("ENG-1", "new")], "nextPageToken": "t2"}
            return httpx.Response(200, json=first)
        assert query["nextPageToken"] == "t2"
        return httpx.Response(200, json={"issues": [issue("ENG-2", "done")], "isLast": True})

    def comments(query: dict[str, str]) -> httpx.Response:
        start = int(query["startAt"])
        page = [
            {"body": _adf(text), "author": {"displayName": "Grace"}, "created": changed}
            for text in ["first", "the narwhal clause"][start : start + 1]
        ]
        return httpx.Response(200, json={"comments": page, "total": 2})

    board.answers[f"{api}/search/jql"] = search
    board.answers[f"{api}/issue/ENG-1/comment"] = comments
    board.answers[f"{api}/issue/ENG-2/comment"] = {"comments": [], "total": 0}
    source = _source(
        factory,
        "jira",
        external_project_key="ENG",
        external_project_id="ENG",
        external_base_url="https://acme.example.com/",
    )

    report = _sync(service, source)

    assert (report.error, report.resources_indexed) == (None, 2)
    basic = base64.b64encode(f"bot@example.com:{KEY}".encode()).decode()
    assert board.headers[0]["authorization"] == f"Basic {basic}"
    hit = _find(service, "narwhal clause")[0]
    where = ("issues/ENG-1", "https://acme.example.com/browse/ENG-1")
    assert (hit.path, hit.metadata["url"]) == where
    assert hit.content.startswith("Issue #ENG-1 [open] Title of ENG-1 (In review, infra)")
    assert "> Body of ENG-1" in hit.content
    closed = {hit.path: hit.content for hit in _find(service, "Title of ENG-2")}
    assert "[closed 2026-01-02]" in closed["issues/ENG-2"]


def test_a_key_that_is_refused_fails_the_sync_and_deletes_nothing(factory, service, board) -> None:
    board.answers[GL] = [_issue(7, "Pelican import", "2026-01-03T00:00:00Z")]
    source = _gitlab(factory)
    _sync(service, source)

    for status, said in ((401, "access was refused"), (404, "not found"), (500, "error 500")):
        board.status = status
        error = _sync(service, source).error
        assert said in error and KEY not in error
        assert _find(service, "Pelican import")[0].path == "issues/7"

    board.status, board.answers[GL] = 200, []  # what a key sees that lost its project
    assert "they are kept" in _sync(service, source).error
    assert _find(service, "Pelican import")


def test_a_switched_off_or_removed_connection_fails_the_sync(factory, service, board) -> None:
    source = _gitlab(factory)
    with factory() as s:
        s.scalars(select(PMConnection)).one().status = "disabled"
        s.commit()
    assert _sync(service, source).error == "the connection of this board is switched off"
    with factory() as s:
        s.delete(s.scalars(select(PMConnection)).one())
        s.commit()
    assert _sync(service, source).error == "this board is not connected any more"
    assert board.asked == []


def test_a_private_address_is_only_read_when_the_operator_allows_it(
    factory, service, board, monkeypatch
) -> None:
    board.answers[GL] = [_issue(7, "Pelican import", "2026-01-03T00:00:00Z")]
    other_port = _gitlab(factory, external_base_url="https://git.internal:8443/api/v4")
    assert "port 8443 is not read" in _sync(service, other_port).error
    plain = _gitlab(
        factory,
        external_base_url="https://git.internal/api/v4",
        external_project_key="acme%2Feng",
        external_project_id="acme%2Feng",
    )
    error = _sync(service, plain).error
    assert "git.internal is not a public address" in error and "SCF_OUTBOUND_ALLOWLIST" in error
    assert board.asked == []

    allowed = get_settings().model_copy(update={"outbound_allowlist": ["git.internal"]})
    monkeypatch.setattr(knowledge_mcp, "get_settings", lambda: allowed)
    assert _sync(service, other_port).error is None
    assert _sync(service, plain).error is None


def test_a_board_that_is_too_busy_is_asked_again_after_the_wait_it_names() -> None:
    waits = iter([httpx.Response(429, headers={"retry-after": "7"}), httpx.Response(200, json=[])])

    def answer(_request: httpx.Request) -> httpx.Response:
        found = next(waits)
        body = httpx.ByteStream(found.content)
        return httpx.Response(found.status_code, headers=found.headers, stream=body)

    inner = httpx.MockTransport(answer)
    client = WebClient(lambda _: SsrfPinnedTransport(inner=inner, allowlist=["b.example.com"]))
    transport = WebTransport(client)
    slept: list[float] = []

    class Busy:
        async def issues(self, cursor: str | None) -> tuple[list[Any], str | None]:
            found = await transport.request("GET", "https://b.example.com/x")
            return list(found.json_body or []), None

        async def comments(self, issue: Any) -> list[Any]:
            raise RateLimitError("later", retry_after=3600)

    fetcher = BoardFetcher(Busy(), str, sleep=slept.append)
    assert fetcher.list_resources(namespaces=None, cursor=None) == ([], None)
    assert slept == [7.0]
    fetcher._issues = {"issues/1": {}}
    with pytest.raises(RateLimitError):  # an hour is left to the next sync
        fetcher.read_resource("issues/1")
    assert slept == [7.0]


def test_a_title_with_a_secret_is_masked_before_it_is_kept(factory, service, board) -> None:
    token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0" * 2
    board.answers[GL] = [_issue(7, f"Pelican {token}", "2026-01-03T00:00:00Z")]
    _sync(service, _gitlab(factory))
    hit = _find(service, "Pelican")[0]
    assert token not in json.dumps([hit.content, hit.metadata])
