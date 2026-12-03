"""``GitHubClient`` integrates a pull request only at the expected head (#195).

Every request is served by an ``httpx.MockTransport``; no live GitHub call.
"""

from __future__ import annotations

import json

import httpx
import pytest

from scf_integrations import GitHubClient, GitHubError, GitHubRefusedError

HEAD = "a" * 40


def _client(handler) -> tuple[GitHubClient, list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return handler(request)

    return GitHubClient(token="ghs_test", transport=httpx.MockTransport(record)), sent


def test_merge_pr_sends_one_request_guarded_by_the_expected_head() -> None:
    client, sent = _client(lambda r: httpx.Response(200, json={"sha": "m" * 40, "merged": True}))

    commit = client.merge_pr("acme/app", 7, method="squash", expected_head=HEAD)

    assert commit == "m" * 40
    assert len(sent) == 1
    assert (sent[0].method, sent[0].url.path) == ("PUT", "/repos/acme/app/pulls/7/merge")
    assert json.loads(sent[0].content) == {"merge_method": "squash", "sha": HEAD}


@pytest.mark.parametrize("status", [405, 409, 422])
def test_merge_pr_raises_a_typed_refusal_when_the_host_refuses(status: int) -> None:
    client, sent = _client(
        lambda r: httpx.Response(status, json={"message": "Head branch was modified"})
    )

    with pytest.raises(GitHubRefusedError) as refused:
        client.merge_pr("acme/app", 7, method="merge", expected_head=HEAD)

    assert refused.value.status_code == status
    assert len(sent) == 1  # never retried into a merge at another head


def test_merge_pr_other_errors_stay_plain_github_errors() -> None:
    client, _ = _client(lambda r: httpx.Response(404, json={"message": "Not Found"}))

    with pytest.raises(GitHubError) as error:
        client.merge_pr("acme/app", 7, method="merge", expected_head=HEAD)

    assert not isinstance(error.value, GitHubRefusedError)


def test_update_pr_branch_is_guarded_and_a_conflict_is_a_refusal() -> None:
    client, sent = _client(lambda r: httpx.Response(202, json={"message": "Updating"}))
    client.update_pr_branch("acme/app", 7, expected_head=HEAD)
    assert (sent[0].method, sent[0].url.path) == ("PUT", "/repos/acme/app/pulls/7/update-branch")
    assert json.loads(sent[0].content) == {"expected_head_sha": HEAD}

    conflict, _ = _client(lambda r: httpx.Response(422, json={"message": "merge conflict"}))
    with pytest.raises(GitHubRefusedError):
        conflict.update_pr_branch("acme/app", 7, expected_head=HEAD)


def test_behind_by_reads_the_comparison() -> None:
    client, sent = _client(lambda r: httpx.Response(200, json={"behind_by": 3}))
    assert client.behind_by("acme/app", "main", HEAD) == 3
    assert sent[0].url.path == f"/repos/acme/app/compare/main...{HEAD}"
