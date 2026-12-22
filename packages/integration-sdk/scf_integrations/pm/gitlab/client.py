"""GitLab REST v4 client over the offline-testable ``PMTransport``.

Mirrors :mod:`scf_integrations.pm.jira.client`: all methods are async,
delegate HTTP to the injected transport (so tests replay
:class:`FixturePMTransport` records with **no** sockets), and target either
gitlab.com or a self-managed instance via ``base_url``. Personal/project
access tokens are sent as the ``PRIVATE-TOKEN`` header (GitLab's convention
for non-OAuth tokens); OAuth deployments pass a full ``Authorization: Bearer``
value instead via ``auth_header``/``auth_header_name``.
"""

from __future__ import annotations

from typing import Any

from scf_contracts.pm import HttpResponse, PMTransport
from scf_integrations.pm.errors import ExternalNotFound, PMAuthError, ProviderError

API = "https://gitlab.com/api/v4"


class GitLabClient:
    def __init__(
        self,
        transport: PMTransport,
        *,
        base_url: str = API,
        auth_header: str | None = None,
        auth_header_name: str = "PRIVATE-TOKEN",
    ) -> None:
        self._t = transport
        self._base = base_url.rstrip("/")
        self._headers: dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if auth_header:
            self._headers[auth_header_name] = auth_header

    def _url(self, path: str) -> str:
        return f"{self._base}{path}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
        params: dict | None = None,
    ) -> HttpResponse:
        resp: HttpResponse = await self._t.request(
            method, self._url(path), headers=self._headers, json=json, params=params
        )
        if resp.status_code in (401, 403):
            raise PMAuthError(f"gitlab auth failed ({resp.status_code})")
        if resp.status_code == 404:
            raise ExternalNotFound(f"gitlab resource not found: {path}")
        if resp.status_code >= 400:
            raise ProviderError(
                f"gitlab error {resp.status_code} on {path}", status_code=resp.status_code
            )
        return resp

    async def get_issue(self, project_id: str, issue_iid: str) -> dict[str, Any]:
        resp = await self._request("GET", f"/projects/{project_id}/issues/{issue_iid}")
        body = resp.json_body or {}
        return dict(body) if isinstance(body, dict) else {}

    async def create_issue(self, project_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        resp = await self._request("POST", f"/projects/{project_id}/issues", json=fields)
        body = resp.json_body or {}
        return dict(body) if isinstance(body, dict) else {}

    async def update_issue(
        self, project_id: str, issue_iid: str, fields: dict[str, Any]
    ) -> dict[str, Any]:
        resp = await self._request("PUT", f"/projects/{project_id}/issues/{issue_iid}", json=fields)
        body = resp.json_body or {}
        return dict(body) if isinstance(body, dict) else {}

    async def list_issues(
        self,
        project_id: str,
        *,
        page: int | None = None,
        per_page: int = 50,
        updated_after: str | None = None,
        newest_first: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None]:
        params: dict[str, Any] = {"page": page or 1, "per_page": per_page}
        if updated_after is not None:
            params |= {"updated_after": updated_after, "order_by": "updated_at", "sort": "asc"}
        elif newest_first:
            params |= {"order_by": "updated_at", "sort": "desc"}
        resp = await self._request("GET", f"/projects/{project_id}/issues", params=params)
        body = resp.json_body or []
        issues = list(body) if isinstance(body, list) else []
        next_page = resp.headers.get("x-next-page") or None
        return issues, next_page or None

    async def list_notes(
        self, project_id: str, issue_iid: str, *, page: int = 1, per_page: int = 100
    ) -> tuple[list[dict[str, Any]], str | None]:
        """One page of an issue's notes, oldest first, and the next page if there is one."""
        resp = await self._request(
            "GET",
            f"/projects/{project_id}/issues/{issue_iid}/notes",
            params={"page": page, "per_page": per_page, "order_by": "created_at", "sort": "asc"},
        )
        body = resp.json_body
        return list(body) if isinstance(body, list) else [], resp.headers.get("x-next-page") or None

    async def create_note(self, project_id: str, issue_iid: str, body: str) -> dict[str, Any]:
        resp = await self._request(
            "POST", f"/projects/{project_id}/issues/{issue_iid}/notes", json={"body": body}
        )
        body_json = resp.json_body or {}
        return dict(body_json) if isinstance(body_json, dict) else {}

    async def me(self) -> dict[str, Any]:
        resp = await self._request("GET", "/user")
        body = resp.json_body or {}
        return dict(body) if isinstance(body, dict) else {}

    async def create_project_hook(self, project_id: str, url: str, token: str) -> dict[str, Any]:
        resp = await self._request(
            "POST",
            f"/projects/{project_id}/hooks",
            json={"url": url, "issues_events": True, "push_events": True, "token": token},
        )
        body = resp.json_body or {}
        return dict(body) if isinstance(body, dict) else {}

    async def delete_project_hook(self, project_id: str, hook_id: str) -> None:
        await self._request("DELETE", f"/projects/{project_id}/hooks/{hook_id}")


__all__ = ["API", "GitLabClient"]
