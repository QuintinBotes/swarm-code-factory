"""GitHub behind the code-host interface (#375): the same REST calls, one token each."""

from __future__ import annotations

import base64
import json

import httpx

from scf_contracts import CodeHost, PullRequestRequest
from scf_integrations.code_hosts import GitHubAppCredentials, GitHubCodeHost

TOKEN = "ghs_" + "k" * 36
REPO = "acme/widgets"


def _pr(number: int) -> dict[str, object]:
    return {
        "number": number,
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "state": "open",
        "head": {"ref": "scf/run-1", "sha": "abc"},
        "base": {"ref": "main"},
        "title": "t",
    }


class FakeGitHub:
    def __init__(self) -> None:
        self.seen: list[tuple[str, str, str]] = []  # (method, path, authorization)

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.seen.append((request.method, path, request.headers["authorization"]))
        if path == f"/repos/{REPO}/pulls":
            if request.method == "GET":
                return httpx.Response(200, json=[_pr(3)])
            return httpx.Response(201, json=_pr(3))
        if path == f"/repos/{REPO}/commits/a1/check-runs":
            run = {"name": "tests", "status": "completed", "conclusion": "failure"}
            return httpx.Response(200, json={"total_count": 1, "check_runs": [run]})
        if path == f"/repos/{REPO}/pulls/3" and request.method == "PATCH":
            return httpx.Response(200, json={**_pr(3), "state": "closed"})
        if path.endswith("/comments") or path.endswith("/refs/heads/scf/run-1"):
            return httpx.Response(201 if request.method == "POST" else 204, json={})
        return httpx.Response(404)


def _host(fake: FakeGitHub, minted: list[tuple[str, dict[str, str]]]) -> GitHubCodeHost:
    creds = GitHubAppCredentials(app_id="1", installation_id="2", private_key_pem="unused")

    def mint(repo: str, permissions: dict[str, str]) -> str:
        minted.append((repo, permissions))
        return TOKEN

    return GitHubCodeHost(creds, mint=mint, transport=httpx.MockTransport(fake.handler))


def test_the_code_host_interface_names_only_what_the_governed_run_uses() -> None:
    ops = {name for name in vars(CodeHost) if not name.startswith("_")}
    assert ops == {
        "token",
        "git_remote",
        "git_env",
        "find_pr",
        "open_pr",
        "comment_pr",
        "update_pr",
        "ci_verdict",
        "close_pr",
        "delete_branch",
    }
    assert isinstance(_host(FakeGitHub(), []), CodeHost)


def test_the_token_is_the_one_repository_mint_and_reaches_git_through_env_only() -> None:
    minted: list[tuple[str, dict[str, str]]] = []
    host = _host(FakeGitHub(), minted)

    assert host.token(REPO, {"contents": "read"}) == TOKEN
    assert minted == [(REPO, {"contents": "read"})]
    assert host.git_remote(REPO) == f"https://github.com/{REPO}.git"
    env = host.git_env(TOKEN)
    assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader"
    encoded = env["GIT_CONFIG_VALUE_0"].removeprefix("AUTHORIZATION: basic ")
    assert base64.b64decode(encoded).decode() == f"x-access-token:{TOKEN}"


def test_each_pull_request_and_branch_operation_is_githubs_rest_call_with_the_token() -> None:
    fake = FakeGitHub()
    host = _host(fake, [])
    request = PullRequestRequest(repo=REPO, title="t", body="b", head="scf/run-1", base="main")

    found = host.find_pr(REPO, "scf/run-1", token=TOKEN)
    host.open_pr(request, token=TOKEN)
    host.comment_pr(REPO, 3, "addressed", token=TOKEN)
    host.update_pr(REPO, 3, "linked", token=TOKEN)
    host.close_pr(REPO, 3, token=TOKEN)
    host.delete_branch(REPO, "scf/run-1", token=TOKEN)

    assert found is not None and found.number == 3
    assert [(m, p) for m, p, _ in fake.seen] == [
        ("GET", f"/repos/{REPO}/pulls"),
        ("POST", f"/repos/{REPO}/pulls"),
        ("POST", f"/repos/{REPO}/issues/3/comments"),
        ("PATCH", f"/repos/{REPO}/pulls/3"),
        ("PATCH", f"/repos/{REPO}/pulls/3"),
        ("DELETE", f"/repos/{REPO}/git/refs/heads/scf/run-1"),
    ]
    assert all(auth == f"Bearer {TOKEN}" for *_, auth in fake.seen)


def test_ci_is_a_verdict_with_a_reason_not_raw_check_runs() -> None:
    fake = FakeGitHub()
    assert _host(fake, []).ci_verdict(REPO, "a1", token=TOKEN) == (
        False,
        "ci_failed: tests",
        [{"name": "tests", "conclusion": "failure", "outcome": "failed"}],
    )
    assert fake.seen == [("GET", f"/repos/{REPO}/commits/a1/check-runs", f"Bearer {TOKEN}")]


def test_the_credentials_never_show_the_key() -> None:
    creds = GitHubAppCredentials(app_id="1", installation_id="2", private_key_pem="PRIVATE")
    assert "PRIVATE" not in repr(creds)
    assert "PRIVATE" not in json.dumps(repr(GitHubCodeHost(creds, mint=lambda *_: TOKEN)))
