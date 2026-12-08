"""Tests for the GitHub App client (plan Task 1.13).

Every request is served by an ``httpx.MockTransport`` from recorded fixtures —
no live GitHub calls. Asserts the *outbound payload* is correct (the plan's
"PR-open builds correct payload (fixture)") and that responses parse into the
frozen ``scf_contracts`` DTOs.
"""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import RequestRecorder, load_fixture, make_transport

from scf_contracts import (
    PRState,
    PullRequest,
    PullRequestRequest,
    RepositoryConnection,
    RepoSyncResult,
)
from scf_integrations import GitHubClient, GitHubError


def _client(handler, *, token: str = "ghs_testtoken") -> GitHubClient:
    return GitHubClient(token=token, transport=make_transport(handler))


# --------------------------------------------------------------------------- #
# open_pr                                                                      #
# --------------------------------------------------------------------------- #


def test_open_pr_builds_correct_payload_and_parses_response() -> None:
    rec = RequestRecorder()

    def handler(request: httpx.Request) -> httpx.Response:
        rec.record(request)
        if request.url.path.endswith("/pulls"):
            return httpx.Response(201, json=load_fixture("pr_created"))
        return httpx.Response(404, json={"message": "not found"})

    client = _client(handler)
    req = PullRequestRequest(
        repo="github.com/org/api",
        title="Add customer search endpoint",
        body="Implements SPEC-17",
        head="forge/TASK-123",
        base="main",
        draft=False,
    )
    pr = client.open_pr(req)

    # Outbound payload is the GitHub create-PR shape.
    sent = json.loads(rec.last.content)
    assert sent == {
        "title": "Add customer search endpoint",
        "head": "forge/TASK-123",
        "base": "main",
        "body": "Implements SPEC-17",
        "draft": False,
    }
    # Hits the owner/repo-normalised endpoint with auth + version headers.
    assert rec.last.url.path == "/repos/org/api/pulls"
    assert rec.last.method == "POST"
    assert rec.last.headers["authorization"] == "Bearer ghs_testtoken"
    assert rec.last.headers["x-github-api-version"]

    # Response parsed into the frozen DTO.
    assert isinstance(pr, PullRequest)
    assert pr.number == 42
    assert pr.state is PRState.OPEN
    assert pr.url == "https://github.com/org/api/pull/42"
    assert pr.head == "forge/TASK-123"
    assert pr.head_sha == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert pr.repo == "github.com/org/api"


def test_open_pr_requests_reviewers_when_provided() -> None:
    rec = RequestRecorder()

    def handler(request: httpx.Request) -> httpx.Response:
        rec.record(request)
        if request.url.path.endswith("/pulls"):
            return httpx.Response(201, json=load_fixture("pr_created"))
        if request.url.path.endswith("/requested_reviewers"):
            return httpx.Response(201, json={})
        return httpx.Response(404, json={})

    client = _client(handler)
    req = PullRequestRequest(
        repo="org/api",
        title="t",
        head="feature",
        base="main",
        reviewers=["alice", "team-backend"],
    )
    client.open_pr(req)

    review_calls = rec.by_path("/requested_reviewers")
    assert len(review_calls) == 1
    body = json.loads(review_calls[0].content)
    # team reviewers (prefixed names) are routed to team_reviewers.
    assert body["reviewers"] == ["alice"]
    assert body["team_reviewers"] == ["team-backend"]


def test_open_pr_draft_payload() -> None:
    rec = RequestRecorder()

    def handler(request: httpx.Request) -> httpx.Response:
        rec.record(request)
        return httpx.Response(201, json=load_fixture("pr_created"))

    client = _client(handler)
    client.open_pr(PullRequestRequest(repo="org/api", title="t", head="h", draft=True))
    assert json.loads(rec.last.content)["draft"] is True


def test_open_pr_raises_on_error_status() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"message": "Validation Failed"})

    client = _client(handler)
    with pytest.raises(GitHubError) as exc:
        client.open_pr(PullRequestRequest(repo="org/api", title="t", head="h"))
    assert exc.value.status_code == 422
    assert "422" in str(exc.value) or "Validation" in str(exc.value)


# --------------------------------------------------------------------------- #
# request_reviews                                                             #
# --------------------------------------------------------------------------- #


def test_request_reviews_posts_reviewers() -> None:
    rec = RequestRecorder()

    def handler(request: httpx.Request) -> httpx.Response:
        rec.record(request)
        return httpx.Response(201, json={})

    client = _client(handler)
    pr = PullRequest(repo="github.com/org/api", number=42)
    result = client.request_reviews(pr, ["bob"])
    assert result is None
    assert rec.last.url.path == "/repos/org/api/pulls/42/requested_reviewers"
    assert json.loads(rec.last.content)["reviewers"] == ["bob"]


# --------------------------------------------------------------------------- #
# sync_repo                                                                    #
# --------------------------------------------------------------------------- #


def test_sync_repo_full_counts_tree_blobs() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/org/api/commits/main":
            return httpx.Response(200, json=load_fixture("commit_head"))
        if path.startswith("/repos/org/api/git/trees/"):
            return httpx.Response(200, json=load_fixture("git_tree"))
        return httpx.Response(404, json={})

    client = _client(handler)
    conn = RepositoryConnection(full_name="github.com/org/api", default_branch="main")
    result = client.sync_repo(conn)
    assert isinstance(result, RepoSyncResult)
    assert result.repo == "github.com/org/api"
    assert result.head_sha == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    # 3 blobs in the recorded tree (the two tree entries are excluded).
    assert result.files_changed == 3
    assert result.indexed == 3
    assert result.deleted == 0


def test_sync_repo_incremental_uses_compare() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/org/api/commits/main":
            return httpx.Response(200, json=load_fixture("commit_head"))
        if path.startswith("/repos/org/api/compare/"):
            return httpx.Response(200, json=load_fixture("compare"))
        return httpx.Response(404, json={})

    client = _client(handler)
    conn = RepositoryConnection(
        full_name="org/api",
        default_branch="main",
        metadata={"last_synced_sha": "0000000000000000000000000000000000000000"},
    )
    result = client.sync_repo(conn)
    assert result.head_sha == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    assert result.files_changed == 3
    # one file removed in the recorded compare fixture.
    assert result.deleted == 1


def test_sync_repo_incremental_noop_when_head_unchanged() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/org/api/commits/main":
            return httpx.Response(200, json=load_fixture("commit_head"))
        raise AssertionError(f"unexpected call: {request.url.path}")

    client = _client(handler)
    conn = RepositoryConnection(
        full_name="org/api",
        metadata={"last_synced_sha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},
    )
    result = client.sync_repo(conn)
    assert result.files_changed == 0
    assert result.head_sha == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


# --------------------------------------------------------------------------- #
# health + repo normalisation                                                 #
# --------------------------------------------------------------------------- #


def test_health_ok() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"resources": {}})

    client = _client(handler)
    health = client.health()
    assert health.healthy is True
    assert health.latency_ms is not None


def test_health_unhealthy_on_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Bad credentials"})

    client = _client(handler)
    health = client.health()
    assert health.healthy is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("github.com/org/api", "org/api"),
        ("https://github.com/org/api", "org/api"),
        ("https://github.com/org/api.git", "org/api"),
        ("git@github.com:org/api.git", "org/api"),
        ("org/api", "org/api"),
        ("org/api/", "org/api"),
    ],
)
def test_owner_repo_normalisation(raw: str, expected: str) -> None:
    assert GitHubClient.owner_repo(raw) == expected


def test_context_manager_closes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    with _client(handler) as client:
        assert client.health().healthy is True


def test_commit_sha_asks_the_host_for_the_commit_a_ref_names() -> None:
    rec = RequestRecorder()

    def handler(request: httpx.Request) -> httpx.Response:
        rec.record(request)
        return httpx.Response(200, json={"sha": "a" * 40})

    assert _client(handler).commit_sha("github.com/acme/widgets", "feature/x") == "a" * 40
    assert rec.requests[0].method == "GET"
    assert rec.requests[0].url.path == "/repos/acme/widgets/commits/feature/x"


@pytest.mark.parametrize("ref", ["", "../../user", "-x", "/etc"])
def test_commit_sha_refuses_what_is_not_a_ref(ref: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never called
        raise AssertionError("no request for a non-ref")

    with pytest.raises(GitHubError, match="not a ref"):
        _client(handler).commit_sha("acme/widgets", ref)


# --------------------------------------------------------------------------- #
# check_runs_for_ref (#280)                                                    #
# --------------------------------------------------------------------------- #


def test_check_runs_for_ref_reads_every_page_of_a_commits_check_runs() -> None:
    rec = RequestRecorder()
    base = "https://api.github.com"

    def handler(request: httpx.Request) -> httpx.Response:
        rec.record(request)
        if request.url.params.get("page") == "2":
            return httpx.Response(
                200, json={"total_count": 2, "check_runs": [{"name": "lint", "status": "queued"}]}
            )
        next_url = f"{base}/repos/acme/widgets/commits/abc123/check-runs?per_page=100&page=2"
        return httpx.Response(
            200,
            json={
                "total_count": 2,
                "check_runs": [{"name": "tests", "status": "completed", "conclusion": "success"}],
            },
            headers={"Link": f'<{next_url}>; rel="next"'},
        )

    runs = _client(handler).check_runs_for_ref("acme/widgets", "abc123")

    assert [r["name"] for r in runs] == ["tests", "lint"]
    first = rec.requests[0]
    assert first.method == "GET"
    assert first.url.path == "/repos/acme/widgets/commits/abc123/check-runs"


# --------------------------------------------------------------------------- #
# get_pull_request + merge_rules (#388)                                        #
# --------------------------------------------------------------------------- #


def test_get_pull_request_returns_the_raw_pull_request() -> None:
    body = {"number": 7, "draft": True, "mergeable_state": "blocked", "head": {"sha": "abc"}}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/org/api/pulls/7"
        return httpx.Response(200, json=body)

    client = _client(handler)
    assert client.get_pull_request("org/api", 7) == body
    assert client.pr_head_commit("org/api", 7) == "abc"


def test_merge_rules_join_rulesets_and_classic_protection() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/org/api/rules/branches/main":
            return httpx.Response(
                200,
                json=[
                    {"type": "pull_request", "parameters": {"required_approving_review_count": 1}},
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [{"context": "ci"}]},
                    },
                    {"type": "deletion"},
                ],
            )
        assert request.url.path == "/repos/org/api/branches/main/protection"
        return httpx.Response(
            200,
            json={
                "required_status_checks": {"contexts": ["lint"], "checks": [{"context": "ci"}]},
                "required_pull_request_reviews": {"required_approving_review_count": 2},
            },
        )

    assert _client(handler).merge_rules("org/api", "main") == (["ci", "lint"], 2)


@pytest.mark.parametrize("classic_status", [403, 404])
def test_unreadable_classic_protection_demands_nothing(classic_status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/rules/branches/main"):
            return httpx.Response(200, json=[])
        return httpx.Response(classic_status, json={"message": "nope"})

    assert _client(handler).merge_rules("org/api", "main") == ([], 0)


def test_merge_rules_raise_when_classic_protection_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/rules/branches/main"):
            return httpx.Response(200, json=[])
        return httpx.Response(500, json={"message": "boom"})

    with pytest.raises(GitHubError):
        _client(handler).merge_rules("org/api", "main")


# --------------------------------------------------------------------------- #
# review comments, permission and replies (#387)                               #
# --------------------------------------------------------------------------- #


def test_list_comments_for_review_reads_one_reviews_inline_comments() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/org/api/pulls/7/reviews/9/comments"
        return httpx.Response(
            200,
            json=[
                {"id": 1, "path": "a.py", "line": 3, "body": "x", "user": {"login": "rev"}},
                {"id": 2, "path": "b.py", "line": None, "original_line": 5, "body": "y"},
            ],
        )

    comments = _client(handler).list_comments_for_review("org/api", 7, 9)
    assert [(c.path, c.line, c.body, c.user) for c in comments] == [
        ("a.py", 3, "x", "rev"),
        ("b.py", 5, "y", None),
    ]


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, {"permission": "write", "role_name": "maintain"}, "maintain"),
        (200, {"permission": "read", "role_name": "triage"}, "triage"),
        (200, {"permission": "admin", "role_name": "admin"}, "admin"),
        (200, {"permission": "write", "role_name": "write"}, "write"),
        (200, {"permission": "read"}, "read"),
        # A custom role reads as the base role GitHub reports for it.
        (200, {"permission": "write", "role_name": "release-manager"}, "write"),
        (200, {"permission": "none", "role_name": "none"}, "none"),
        (200, {"permission": "superuser"}, "none"),
        (200, {}, "none"),
        (404, {"message": "Not Found"}, "none"),
    ],
)
def test_collaborator_permission(status: int, body: dict[str, str], expected: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/repos/org/api/collaborators/rev/permission"
        return httpx.Response(status, json=body)

    assert _client(handler).collaborator_permission("org/api", "rev") == expected


def test_collaborator_permission_raises_when_github_fails() -> None:
    client = _client(lambda _r: httpx.Response(502, json={"message": "bad gateway"}))
    with pytest.raises(GitHubError):
        client.collaborator_permission("org/api", "rev")


def test_create_issue_comment_posts_the_body() -> None:
    rec = RequestRecorder()

    def handler(request: httpx.Request) -> httpx.Response:
        rec.record(request)
        return httpx.Response(201, json={"id": 1})

    _client(handler).create_issue_comment("org/api", 7, "done")
    assert rec.last.url.path == "/repos/org/api/issues/7/comments"
    assert json.loads(rec.last.content) == {"body": "done"}


# --------------------------------------------------------------------------- #
# mark_pr_ready (#181)                                                         #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("base_url", "graphql"),
    [
        ("https://api.github.com", "https://api.github.com/graphql"),
        ("https://ghe.example/api/v3", "https://ghe.example/api/graphql"),
    ],
)
@pytest.mark.parametrize("draft", [True, False])
def test_mark_pr_ready_uses_graphql_only_for_a_draft(
    base_url: str, graphql: str, draft: bool
) -> None:
    rec = RequestRecorder()

    def handler(request: httpx.Request) -> httpx.Response:
        rec.record(request)
        if request.method == "GET":
            return httpx.Response(200, json={"number": 7, "node_id": "PR_n7", "draft": draft})
        return httpx.Response(200, json={"data": {"markPullRequestReadyForReview": {}}})

    client = GitHubClient(token="t", base_url=base_url, transport=make_transport(handler))
    client.mark_pr_ready("acme/widgets", 7)

    assert rec.requests[0].url.path.endswith("/repos/acme/widgets/pulls/7")
    if not draft:
        assert len(rec.requests) == 1  # already ready: nothing to change
        return
    sent = rec.requests[1]
    assert (sent.method, str(sent.url)) == ("POST", graphql)
    assert json.loads(sent.content)["variables"] == {"id": "PR_n7"}


def test_mark_pr_ready_raises_on_a_graphql_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"node_id": "PR_n7", "draft": True})
        return httpx.Response(200, json={"errors": [{"message": "not permitted"}]})

    with pytest.raises(GitHubError, match="not permitted"):
        _client(handler).mark_pr_ready("acme/widgets", 7)
