"""GitLab as a code host (#376), against an ``httpx.MockTransport`` only."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest

from scf_contracts import CodeHost, PullRequestRequest
from scf_integrations.code_hosts.gitlab import (
    GitLabCodeHost,
    GitLabCredentials,
    GitLabError,
    GitLabRateLimited,
    lookup_project,
)
from scf_integrations.github import RetryPolicy

TOKEN = "glpat-" + "s" * 20
REPO = "acme/app"
PROJECT = "/api/v4/projects/42"


class FakeGitLab:
    """One project's merge requests, pipelines and notes."""

    def __init__(self, pipelines: list[dict[str, Any]] | None = None) -> None:
        self.mrs: list[dict[str, Any]] = []
        self.pipelines = pipelines or []
        self.jobs: list[dict[str, Any]] = []
        self.seen: list[httpx.Request] = []
        self.limited = 0  # 429 answers still to give

    def _mr(self, iid: int, body: dict[str, Any]) -> dict[str, Any]:
        return {
            "iid": iid,
            "web_url": f"https://gitlab.example.com/{REPO}/-/merge_requests/{iid}",
            "state": "opened",
            "title": body["title"],
            "source_branch": body["source_branch"],
            "target_branch": body["target_branch"],
            "sha": "abc",
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if self.limited:
            self.limited -= 1
            return httpx.Response(429, headers={"Retry-After": "2"})
        path, method = request.url.path, request.method
        if path == f"{PROJECT}/merge_requests" and method == "GET":
            branch = request.url.params["source_branch"]
            return httpx.Response(200, json=[m for m in self.mrs if m["source_branch"] == branch])
        if path == f"{PROJECT}/merge_requests" and method == "POST":
            self.mrs.append(self._mr(len(self.mrs) + 1, json.loads(request.content)))
            return httpx.Response(201, json=self.mrs[-1])
        if path == f"{PROJECT}/pipelines":
            return httpx.Response(200, json=self.pipelines)
        if path == f"{PROJECT}/pipelines/9/jobs":
            return httpx.Response(200, json=self.jobs)
        if path.startswith(f"{PROJECT}/merge_requests/1"):
            return httpx.Response(200 if method == "PUT" else 201, json={"id": 1})
        if path == f"{PROJECT}/repository/branches/scf%2Frun-1":
            return httpx.Response(204)
        return httpx.Response(404, json={"message": "404 Not Found"})


def _host(fake: FakeGitLab, slept: list[float] | None = None) -> GitLabCodeHost:
    creds = GitLabCredentials(token=TOKEN, project_id="42", base_url="https://gitlab.example.com")
    return GitLabCodeHost(
        creds,
        transport=httpx.MockTransport(fake.handler),
        retry=RetryPolicy(max_attempts=3),
        sleep=(slept if slept is not None else []).append,
    )


def _request() -> PullRequestRequest:
    return PullRequestRequest(repo=REPO, title="t", body="b", head="scf/run-1", base="main")


def test_gitlab_is_a_code_host_whose_token_reaches_git_through_env_only() -> None:
    host = _host(FakeGitLab())
    assert isinstance(host, CodeHost)
    assert host.token(REPO, {"contents": "write"}) == TOKEN
    assert host.git_remote(REPO) == f"https://gitlab.example.com/{REPO}.git"
    env = host.git_env(TOKEN)
    assert TOKEN not in json.dumps(env) and TOKEN not in host.git_remote(REPO)
    encoded = env["GIT_CONFIG_VALUE_0"].removeprefix("AUTHORIZATION: basic ")
    assert base64.b64decode(encoded).decode() == f"oauth2:{TOKEN}"
    assert TOKEN not in repr(host)


def test_opening_a_merge_request_is_idempotent() -> None:
    """Criterion 4: a retry finds the open merge request for the branch and returns it."""
    fake = FakeGitLab()
    host = _host(fake)

    first = host.open_pr(_request(), token=TOKEN)
    again = host.open_pr(_request(), token=TOKEN)

    assert len(fake.mrs) == 1
    assert (first.number, first.url) == (again.number, again.url) == (1, fake.mrs[0]["web_url"])
    assert host.find_pr(REPO, "scf/run-1", token=TOKEN) == first
    lookups = [r for r in fake.seen if r.method == "GET"]
    assert all(r.url.params["state"] == "opened" for r in lookups)
    assert all(r.headers["private-token"] == TOKEN for r in fake.seen)
    posted = json.loads(next(r for r in fake.seen if r.method == "POST").content)
    assert posted == {
        "source_branch": "scf/run-1",
        "target_branch": "main",
        "title": "t",
        "description": "b",
    }


@pytest.mark.parametrize(
    ("pipelines", "verdict"),
    [
        ([{"id": 9, "status": "success"}], (True, "ci_green")),
        ([{"id": 9, "status": "failed"}], (False, "ci_failed: failed")),
        ([{"id": 9, "status": "canceled"}], (False, "ci_failed: canceled")),
        ([{"id": 9, "status": "skipped"}], (False, "ci_failed: skipped")),
        ([{"id": 9, "status": "running"}], (False, "ci_pending: running")),
        ([], (False, "ci_no_pipeline")),
    ],
)
def test_ci_is_the_latest_pipeline_for_the_commit(
    pipelines: list[dict[str, Any]], verdict: tuple[bool, str]
) -> None:
    """Criterion 5."""
    fake = FakeGitLab(pipelines)
    green, reason, _ = _host(fake).ci_verdict(REPO, "a1" * 20, token=TOKEN)
    assert (green, reason) == verdict
    read = fake.seen[0]
    assert dict(read.url.params) == {
        "sha": "a1" * 20,
        "order_by": "id",
        "sort": "desc",
        "per_page": "1",
    }


def test_each_pipeline_job_is_a_check_mapped_as_the_github_host_maps_a_check_run() -> None:
    """#394: the merge guard records each check; GitLab's jobs take GitHub's conclusions."""
    fake = FakeGitLab([{"id": 9, "status": "running"}])
    statuses = [
        ("unit", "success", False),
        ("lint", "failed", False),
        ("flaky", "failed", True),
        ("old", "canceled", False),
        ("docs", "skipped", False),
        ("deploy", "manual", True),
        ("gate", "manual", False),
        ("e2e", "running", False),
    ]
    fake.jobs = [{"name": n, "status": s, "allow_failure": a} for n, s, a in statuses]

    *_, checks = _host(fake).ci_verdict(REPO, "a1", token=TOKEN)

    assert [(c["name"], c["conclusion"], c["outcome"]) for c in checks] == [
        ("unit", "success", "passed"),
        ("lint", "failure", "failed"),
        ("flaky", "neutral", "passed"),
        ("old", "cancelled", "failed"),
        ("docs", "skipped", "passed"),
        ("deploy", "skipped", "passed"),
        ("gate", None, "pending"),
        ("e2e", None, "pending"),
    ]
    assert fake.seen[1].url.path == f"{PROJECT}/pipelines/9/jobs"


def test_a_429_waits_for_retry_after_then_surfaces_as_a_typed_error() -> None:
    """Criterion 6: retried within the budget, then ``GitLabRateLimited``."""
    fake, slept = FakeGitLab([{"id": 9, "status": "success"}]), []
    fake.limited = 2
    assert _host(fake, slept).ci_verdict(REPO, "a1", token=TOKEN) == (True, "ci_green", [])
    assert slept == [2.0, 2.0]

    fake.limited, slept[:] = 3, []
    with pytest.raises(GitLabRateLimited) as caught:
        _host(fake, slept).ci_verdict(REPO, "a1", token=TOKEN)
    assert caught.value.status_code == 429 and slept == [2.0, 2.0]


def test_comment_close_and_delete_are_gitlabs_rest_calls() -> None:
    fake = FakeGitLab()
    host = _host(fake)
    host.comment_pr(REPO, 1, "addressed", token=TOKEN)
    host.update_pr(REPO, 1, "linked", token=TOKEN)
    host.close_pr(REPO, 1, token=TOKEN)
    host.delete_branch(REPO, "scf/run-1", token=TOKEN)
    host.delete_branch(REPO, "gone", token=TOKEN)  # already deleted is done
    assert [(r.method, r.url.raw_path.decode()) for r in fake.seen] == [
        ("POST", f"{PROJECT}/merge_requests/1/notes"),
        ("PUT", f"{PROJECT}/merge_requests/1"),
        ("PUT", f"{PROJECT}/merge_requests/1"),
        ("DELETE", f"{PROJECT}/repository/branches/scf%2Frun-1"),
        ("DELETE", f"{PROJECT}/repository/branches/gone"),
    ]
    assert json.loads(fake.seen[1].content) == {"description": "linked"}
    assert json.loads(fake.seen[2].content) == {"state_event": "close"}


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_token_that_cannot_read_the_project_is_refused(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.raw_path.decode() == "/api/v4/projects/acme%2Fapp":
            return httpx.Response(200, json={"id": 42, "default_branch": "trunk"})
        return httpx.Response(status, json={"message": "nope"})

    transport = httpx.MockTransport(handler)
    assert lookup_project("https://gitlab.example.com", TOKEN, REPO, transport=transport) == (
        "42",
        "trunk",
    )
    with pytest.raises(GitLabError) as caught:
        lookup_project("https://gitlab.example.com", TOKEN, "acme/other", transport=transport)
    assert caught.value.status_code == status and TOKEN not in str(caught.value)
