"""GitLab as a code host (#376): gitlab.com or a self-managed instance, REST v4.

The workspace connects one project with a project (or group) access token. Such a
token's scopes are fixed when it is made, so :meth:`GitLabCodeHost.token` returns it
as is: GitLab cannot narrow it per step the way a GitHub App token is.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from scf_contracts import PRState, PullRequest, PullRequestRequest
from scf_integrations.code_hosts.base import token_git_env
from scf_integrations.errors import IntegrationError
from scf_integrations.github import RetryPolicy

DEFAULT_BASE_URL = "https://gitlab.com"
#: The vault secret holding one connection's ``{"base_url", "token"}``.
SECRET_PREFIX = "gitlab-code-host:"  # nosec B105  # a vault key prefix, not a password

#: Pipeline statuses that fail CI; ``success`` passes and any other is still pending.
_CI_FAILED = frozenset({"failed", "canceled", "skipped"})
#: A finished job's status as the check-run conclusion GitHub would report (#394).
_JOB_CONCLUSION = {
    "success": "success",
    "failed": "failure",
    "canceled": "cancelled",
    "canceling": "cancelled",
    "skipped": "skipped",
}
_MR_STATE = {"opened": PRState.OPEN, "closed": PRState.CLOSED, "merged": PRState.MERGED}


class GitLabError(IntegrationError):
    """A GitLab API call returned an error response."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        self.status_code = status_code
        super().__init__(
            message if status_code is None else f"GitLab API error {status_code}: {message}"
        )


class GitLabRateLimited(GitLabError):
    """GitLab still answered 429 once the retry budget was spent."""


def secret_name(connection_id: object) -> str:
    return f"{SECRET_PREFIX}{connection_id}"


@dataclass(frozen=True, repr=False)
class GitLabCredentials:
    token: str
    project_id: str
    base_url: str = DEFAULT_BASE_URL
    git_base_url: str | None = None  # where git clones from; the instance itself unless set

    def __repr__(self) -> str:  # never print the token
        return f"GitLabCredentials(project={self.project_id!r}, base_url={self.base_url!r})"


def _request(
    client: httpx.Client,
    method: str,
    path: str,
    *,
    retry: RetryPolicy,
    sleep: Callable[[float], None],
    **kwargs: Any,
) -> httpx.Response:
    """One call; a 429 waits for ``Retry-After`` within ``retry``'s attempts (#376)."""
    for attempt in range(1, retry.max_attempts + 1):
        resp = client.request(method, path, **kwargs)
        if resp.status_code != 429:
            break
        if attempt == retry.max_attempts:
            raise GitLabRateLimited("rate limited", status_code=429)
        try:
            wait = float(resp.headers.get("retry-after", retry.base_delay_s))
        except ValueError:
            wait = retry.base_delay_s
        sleep(min(max(wait, 0.0), retry.max_delay_s))
    if resp.status_code >= 300:  # a redirect is not followed: the token goes nowhere else
        try:
            message = str(resp.json().get("message", ""))
        except (ValueError, AttributeError):  # a proxy's page, not GitLab's JSON
            message = ""
        raise GitLabError(f"{method} {path} {message}".strip(), status_code=resp.status_code)
    return resp


def _client(base_url: str, token: str, transport: httpx.BaseTransport | None) -> httpx.Client:
    return httpx.Client(
        base_url=f"{base_url.rstrip('/')}/api/v4",
        headers={"PRIVATE-TOKEN": token, "Accept": "application/json"},
        transport=transport,
        timeout=30.0,
    )


def lookup_project(
    base_url: str, token: str, path: str, *, transport: httpx.BaseTransport | None = None
) -> tuple[str, str]:
    """``(numeric project id, default branch)`` of ``path`` as ``token`` sees it.

    A token that cannot read the project raises :class:`GitLabError` (401, 403, 404).
    """
    with _client(base_url, token, transport) as client:
        resp = _request(
            client,
            "GET",
            f"/projects/{quote(path, safe='')}",
            retry=RetryPolicy(),
            sleep=time.sleep,
        )
    try:
        body = resp.json()
        return str(body["id"]), str(body.get("default_branch") or "main")
    except (ValueError, KeyError, TypeError, AttributeError):
        raise GitLabError("the answer is not a project", status_code=resp.status_code) from None


def _job_check(job: dict[str, Any]) -> dict[str, Any]:
    """One job as ``{name, conclusion, outcome}``, mapped as the GitHub host maps a check run.

    A failure the job allows is ``neutral`` and an optional manual job is ``skipped``:
    both pass, as neither fails the pipeline. An unfinished job is pending.
    """
    status = str(job.get("status"))
    conclusion = _JOB_CONCLUSION.get(status)
    if job.get("allow_failure") and status in {"failed", "manual"}:
        conclusion = "neutral" if status == "failed" else "skipped"
    if conclusion is None:
        outcome = "pending"
    else:
        outcome = "passed" if conclusion in {"success", "neutral", "skipped"} else "failed"
    return {"name": job.get("name"), "conclusion": conclusion, "outcome": outcome}


@dataclass(frozen=True)
class GitLabCodeHost:
    credentials: GitLabCredentials
    transport: httpx.BaseTransport | None = None
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    sleep: Callable[[float], None] = time.sleep
    #: Checks the address git is about to use: returns the IP to connect to, or ``None``
    #: for a host the operator allows by name, or raises.
    git_address: Callable[[str], str | None] | None = None

    def _call(self, token: str, method: str, path: str, **kwargs: Any) -> httpx.Response:
        with _client(self.credentials.base_url, token, self.transport) as client:
            project = f"/projects/{self.credentials.project_id}"
            return _request(
                client, method, project + path, retry=self.retry, sleep=self.sleep, **kwargs
            )

    def token(self, repo: str, permissions: Mapping[str, str]) -> str:
        return self.credentials.token

    @property
    def _git_base(self) -> str:
        return self.credentials.git_base_url or self.credentials.base_url

    def git_remote(self, repo: str) -> str:
        return f"{self._git_base.rstrip('/')}/{repo}.git"

    def git_env(self, token: str) -> dict[str, str]:
        config = {"http.followRedirects": "false"}  # git would send the token along
        if self.git_address is not None:
            url = httpx.URL(self._git_base)
            ip = self.git_address(self._git_base)
            if ip not in (None, url.host):
                config["http.curloptResolve"] = f"{url.host}:{url.port or 443}:{ip}"
        env = token_git_env("oauth2", token)  # GitLab takes any non-blank user name
        for i, (key, value) in enumerate(config.items(), start=1):
            env |= {f"GIT_CONFIG_KEY_{i}": key, f"GIT_CONFIG_VALUE_{i}": value}
        return env | {"GIT_CONFIG_COUNT": str(len(config) + 1)}

    @staticmethod
    def _pr(repo: str, mr: dict[str, Any]) -> PullRequest:
        return PullRequest(
            repo=repo,
            number=int(mr["iid"]),
            url=mr.get("web_url"),
            state=_MR_STATE.get(str(mr.get("state")), PRState.CLOSED),
            title=mr.get("title"),
            head=mr.get("source_branch"),
            base=str(mr.get("target_branch") or "main"),
            head_sha=mr.get("sha"),
        )

    def find_pr(self, repo: str, head: str, *, token: str) -> PullRequest | None:
        params = {"source_branch": head, "state": "opened", "per_page": 1}
        found = self._call(token, "GET", "/merge_requests", params=params).json()
        return self._pr(repo, found[0]) if found else None

    def open_pr(self, request: PullRequestRequest, *, token: str) -> PullRequest:
        """Idempotent: an open merge request for the branch is returned, not repeated."""
        existing = self.find_pr(request.repo, request.head, token=token)
        if existing is not None:
            return existing
        payload = {
            "source_branch": request.head,
            "target_branch": request.base,
            "title": request.title,
            "description": request.body or "",
        }
        return self._pr(
            request.repo, self._call(token, "POST", "/merge_requests", json=payload).json()
        )

    def comment_pr(self, repo: str, number: int, body: str, *, token: str) -> None:
        self._call(token, "POST", f"/merge_requests/{number}/notes", json={"body": body})

    def update_pr(self, repo: str, number: int, body: str, *, token: str) -> None:
        self._call(token, "PUT", f"/merge_requests/{number}", json={"description": body})

    def ci_verdict(
        self, repo: str, ref: str, *, token: str
    ) -> tuple[bool, str, list[dict[str, Any]]]:
        """The latest pipeline for commit ``ref``: success passes, anything else does not.

        Its jobs come back as checks in the GitHub host's shape (#394).
        """
        params = {"sha": ref, "order_by": "id", "sort": "desc", "per_page": 1}
        pipelines = self._call(token, "GET", "/pipelines", params=params).json()
        if not pipelines:
            return False, "ci_no_pipeline", []
        pipeline = pipelines[0]
        # shortcut: the first 100 jobs only; page through them if pipelines grow past that.
        jobs = self._call(
            token, "GET", f"/pipelines/{int(pipeline['id'])}/jobs", params={"per_page": 100}
        ).json()
        checks = [_job_check(job) for job in jobs]
        status = str(pipeline.get("status"))
        if status == "success":
            return True, "ci_green", checks
        reason = f"ci_failed: {status}" if status in _CI_FAILED else f"ci_pending: {status}"
        return False, reason, checks

    def close_pr(self, repo: str, number: int, *, token: str) -> None:
        self._call(token, "PUT", f"/merge_requests/{number}", json={"state_event": "close"})

    def delete_branch(self, repo: str, branch: str, *, token: str) -> None:
        try:
            self._call(token, "DELETE", f"/repository/branches/{quote(branch, safe='')}")
        except GitLabError as exc:  # already gone is done
            if exc.status_code != 404:
                raise


__all__ = [
    "DEFAULT_BASE_URL",
    "GitLabCodeHost",
    "GitLabCredentials",
    "GitLabError",
    "GitLabRateLimited",
    "lookup_project",
    "secret_name",
]
