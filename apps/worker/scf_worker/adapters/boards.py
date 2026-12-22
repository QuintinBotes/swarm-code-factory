"""The issues of a connected GitLab or Jira board, as a knowledge source (#780).

:class:`BoardFetcher` lists every issue and reads the comments of those that changed. It is
the sync's chunker too: an issue becomes the same passages as a GitHub issue does
(:func:`~scf_knowledge.tracker.issue_chunks`).

An issue and its comments are what the board's own key can see, whoever may see it there.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from collections.abc import Callable, Coroutine
from typing import Any, Protocol
from urllib.parse import quote, urlencode

from scf_contracts.dtos import Chunk
from scf_contracts.pm import HttpResponse
from scf_db.models import KnowledgeSource
from scf_db.models.enums import PMConnectionStatus
from scf_db.models.pm import PMConnection
from scf_integrations.pm.errors import (
    AnswerTooLarge,
    ExternalNotFound,
    PMAuthError,
    ProviderError,
    RateLimitError,
)
from scf_integrations.pm.gitlab.adapter import GitLabAdapter
from scf_integrations.pm.gitlab.client import GitLabClient
from scf_integrations.pm.jira.adapter import JiraAdapter
from scf_integrations.pm.jira.client import JiraClient
from scf_integrations.pm.jira.mapping import adf_to_markdown
from scf_knowledge.fetch import FetchError, TooLargeError, WebClient
from scf_knowledge.mcp_chunking import McpResourceSnapshot
from scf_knowledge.mcp_indexer import ResourceRef
from scf_knowledge.tracker import issue_chunks

__all__ = ["BoardFetcher", "Connections", "WebTransport", "board_fetcher"]

MAX_ANSWER_BYTES = 25_000_000
#: The longest a sync waits when a board asks it to slow down, and how often it asks.
MAX_WAIT_SECONDS = 60.0
MAX_TRIES = 4
#: The most pages of comments one issue may have: 5,000 comments, with 100 on a page.
MAX_COMMENT_PAGES = 50
#: The most issues one sync asks for by themselves, to know whether they are gone.
MAX_GONE_CHECKS = 500

_JIRA_FIELDS = "summary,description,status,labels,created,updated,resolutiondate,reporter"

Item = dict[str, Any]


class Board(Protocol):
    """One board. An issue is in the shape :func:`issue_chunks` takes, with its ``token``."""

    def issues(self, cursor: str | None) -> Coroutine[Any, Any, tuple[list[Item], str | None]]: ...

    def comments(self, issue: Item) -> Coroutine[Any, Any, list[Item]]: ...

    def exists(self, number: str) -> Coroutine[Any, Any, bool]:
        """Whether the issue is on this board; may also raise :class:`ExternalNotFound`."""
        ...


class WebTransport:
    """What a board's client sends its requests through: read-only, with the fetcher's limits."""

    def __init__(self, client: WebClient) -> None:
        self._client = client

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict | None = None,
        json: dict | None = None,
        params: dict | None = None,
    ) -> HttpResponse:
        if method != "GET" or json is not None:
            raise ProviderError("a knowledge source only reads")
        address = f"{url}?{urlencode(params)}" if params else url
        try:
            answer = self._client.get(address, max_bytes=MAX_ANSWER_BYTES, headers=headers)
        except TooLargeError as exc:
            raise AnswerTooLarge(str(exc)) from exc
        except FetchError as exc:
            if exc.status == 429:
                raise RateLimitError(str(exc), retry_after=exc.retry_after) from exc
            if exc.status is None:
                raise ProviderError(str(exc)) from exc
            return HttpResponse(status_code=exc.status)
        return HttpResponse(
            status_code=200, json_body=_json(answer.body), headers=dict(answer.headers)
        )


def _json(body: bytes) -> Any:
    try:
        return json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise ProviderError("the board gave an answer that is not JSON") from exc


class BoardFetcher:
    """The issues of one board: a document each, at ``issues/<number or key>``."""

    #: Its list is the whole board, so an issue that is not there any more is gone.
    partial = False

    def __init__(
        self,
        board: Board,
        redact: Callable[[str], str],
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._board, self._redact, self._sleep = board, redact, sleep
        self._issues: dict[str, Item] = {}
        self._chunks: list[Chunk] = []
        self.skipped: list[tuple[str, str]] = []

    def list_resources(
        self, *, namespaces: list[str] | None, cursor: str | None
    ) -> tuple[list[ResourceRef], str | None]:
        issues, following = self._ask(lambda: self._board.issues(cursor))
        self._issues = {f"issues/{issue['number']}": issue for issue in issues}
        return [
            ResourceRef(
                uri=uri,
                title=self._redact(str(issue["title"] or ""))[:1000],
                url=issue["url"],
                change_token=issue["token"],
            )
            for uri, issue in self._issues.items()
        ], following

    def read_resource(self, uri: str) -> McpResourceSnapshot:
        issue = self._issues[uri]
        comments: list[Item] = []
        partial = False
        try:
            comments = self._ask(lambda: self._board.comments(issue))
        except (ExternalNotFound, AnswerTooLarge) as exc:  # of this issue only
            partial = True
            reason = "too_large" if isinstance(exc, AnswerTooLarge) else "comments_not_found"
            self.skipped.append((uri, reason))
        self._chunks = issue_chunks(issue, comments, redact=self._redact)
        return McpResourceSnapshot(
            uri=uri,
            content="\n".join(chunk.content for chunk in self._chunks),
            connection_slug="",
            mime_type="text/markdown",
            partial=partial,
        )

    def gone(self, uris: list[str]) -> list[str]:
        """Which of ``uris`` the board says are gone, or are not for this key any more.

        Not being listed doesn't say so: an issue that changes during a sync moves to a page
        that was read already. The issues above the limit are left to the next syncs; which
        ones is chance, so that none is always left.
        """
        asked = random.sample(uris, min(len(uris), MAX_GONE_CHECKS))  # nosec B311  # no secret
        found = [uri for uri in asked if self._is_gone(uri)]
        # A key that lost the whole board isn't told apart by asking for one issue.
        if found and not self._ask(lambda: self._board.issues(None))[0]:
            raise ValueError("the board shows no issues any more; what was read is kept")
        return found

    def _is_gone(self, uri: str) -> bool:
        try:
            return not self._ask(lambda: self._board.exists(uri.removeprefix("issues/")))
        except ExternalNotFound:
            return True

    def chunk(self, snapshot: McpResourceSnapshot) -> list[Chunk]:
        """The passages of the issue that was read last, which is what ``snapshot`` is of."""
        about = {"resource_uri": snapshot.uri, "title": snapshot.title, "url": snapshot.url}
        return [
            chunk.model_copy(update={"metadata": {**chunk.metadata, **about}})
            for chunk in self._chunks
        ]

    def _ask[T](self, call: Callable[[], Coroutine[Any, Any, T]]) -> T:
        tries = 0
        while True:
            tries += 1
            try:
                return asyncio.run(call())
            except PMAuthError as exc:
                raise ValueError(f"access was refused: {exc}") from exc
            except RateLimitError as exc:
                wait = exc.retry_after or 5.0
                if tries == MAX_TRIES or wait > MAX_WAIT_SECONDS:
                    raise  # the next sync goes on where this one stopped
                self._sleep(wait)


class _GitLab:
    def __init__(self, client: GitLabClient, project: str) -> None:
        self._client, self._project = client, quote(project, safe="%")

    async def issues(self, cursor: str | None) -> tuple[list[Item], str | None]:
        found, following = await self._client.list_issues(
            self._project, page=int(cursor or 1), per_page=100, newest_first=True
        )
        return [
            {
                "number": issue["iid"],
                "title": issue.get("title"),
                "body": issue.get("description"),
                "state": "closed" if issue.get("state") == "closed" else "open",
                "closed_at": issue.get("closed_at"),
                "created_at": issue.get("created_at"),
                "labels": [{"name": label} for label in issue.get("labels") or []],
                "user": {"login": (issue.get("author") or {}).get("username")},
                "url": issue.get("web_url"),
                "notes": issue.get("user_notes_count"),
                "token": f"{issue.get('updated_at')}|{issue.get('user_notes_count')}",
            }
            for issue in found
        ], following

    async def comments(self, issue: Item) -> list[Item]:
        notes: list[Item] = []
        page = "1" if issue["notes"] != 0 else None
        pages = 0
        while page:
            pages += 1
            if pages > MAX_COMMENT_PAGES:
                raise AnswerTooLarge(f"more than {MAX_COMMENT_PAGES} pages of comments")
            found, page = await self._client.list_notes(
                self._project, str(issue["number"]), page=int(page)
            )
            notes += found
        return [
            {
                "body": note.get("body"),
                "created_at": note.get("created_at"),
                "user": {"login": (note.get("author") or {}).get("username")},
            }
            for note in notes
            if not note.get("system")  # "changed the label", and the like
        ]

    async def exists(self, number: str) -> bool:
        await self._client.get_issue(self._project, number)
        return True


class _Jira:
    def __init__(self, client: JiraClient, project_key: str, site: str) -> None:
        self._client, self._site = client, site.rstrip("/")
        key = project_key.replace("\\", "\\\\").replace('"', '\\"')
        self._jql = f'project = "{key}" ORDER BY updated DESC'

    async def issues(self, cursor: str | None) -> tuple[list[Item], str | None]:
        found, following = await self._client.search_page(self._jql, _JIRA_FIELDS, cursor)
        return [self._issue(issue) for issue in found], following

    def _issue(self, issue: Item) -> Item:
        fields = issue.get("fields") or {}
        status = fields.get("status") or {}
        done = (status.get("statusCategory") or {}).get("key") == "done"
        names = [status.get("name"), *(fields.get("labels") or [])]
        return {
            "number": issue["key"],
            "title": fields.get("summary"),
            "body": adf_to_markdown(fields.get("description")),
            "state": "closed" if done else "open",
            "closed_at": fields.get("resolutiondate") or fields.get("updated"),
            "created_at": fields.get("created"),
            "labels": [{"name": name} for name in names if name],
            "user": {"login": (fields.get("reporter") or {}).get("displayName")},
            "url": f"{self._site}/browse/{issue['key']}" if self._site else None,
            "token": fields.get("updated"),
        }

    async def comments(self, issue: Item) -> list[Item]:
        return [
            {
                "body": adf_to_markdown(comment.get("body")),
                "created_at": comment.get("created"),
                "user": {"login": (comment.get("author") or {}).get("displayName")},
            }
            for comment in await self._client.list_comments(
                str(issue["number"]), max_pages=MAX_COMMENT_PAGES
            )
        ]

    async def exists(self, number: str) -> bool:
        # One that moved to another project is found by its old key too.
        return (await self._client.get_issue(number)).get("key", number) == number


class Connections(Protocol):
    """``PMConnectionService``, whose adapters send through a :class:`WebTransport`."""

    def get(self, workspace_id: uuid.UUID, connection_id: uuid.UUID) -> PMConnection: ...

    def key_is_missing(self, connection: PMConnection) -> bool: ...

    def adapter_for(self, connection: PMConnection) -> Any: ...


def board_fetcher(
    source: KnowledgeSource, connections: Connections, redact: Callable[[str], str]
) -> BoardFetcher:
    """What reads ``source``, with the key its board was connected with."""
    try:
        connection = connections.get(
            source.workspace_id, uuid.UUID(str((source.config or {}).get("pm_connection_id")))
        )
    except (LookupError, ValueError) as exc:
        raise ValueError("this board is not connected any more") from exc
    if connection.status == PMConnectionStatus.DISABLED:
        raise ValueError("the connection of this board is switched off")
    if connections.key_is_missing(connection):  # a public board answers without one, with less
        raise ValueError("the key of this board could not be read")
    adapter = connections.adapter_for(connection)
    if isinstance(adapter, GitLabAdapter):
        board: Board = _GitLab(adapter.client, connection.external_project_id)
    elif isinstance(adapter, JiraAdapter):
        board = _Jira(
            adapter.client, connection.external_project_key, connection.external_base_url or ""
        )
    else:
        raise ValueError("only a GitLab or a Jira board can be read")
    return BoardFetcher(board, redact)
