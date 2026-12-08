"""``GitHubClient`` reads a branch's merge queue rule and drives the queue (#259).

Every request is served by an ``httpx.MockTransport``; no live GitHub call.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from scf_integrations import GitHubClient, GitHubError, GitHubRefusedError

HEAD = "a" * 40
PR_ID = "PR_kwDOAbc123"


def _client(
    handler: Callable[[httpx.Request], httpx.Response], base_url: str = "https://api.github.com"
) -> tuple[GitHubClient, list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return handler(request)

    client = GitHubClient(
        token="ghs_test", base_url=base_url, transport=httpx.MockTransport(record)
    )
    return client, sent


def _graphql(data: dict[str, Any]) -> Callable[[httpx.Request], httpx.Response]:
    return lambda r: httpx.Response(200, json={"data": data})


# --------------------------------------------------------------------------- #
# Criterion 1: whether the branch's active rules include the merge queue       #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("rules", "expected"),
    [
        ([{"type": "pull_request"}, {"type": "merge_queue", "parameters": {}}], True),
        ([{"type": "pull_request"}, {"type": "required_status_checks"}], False),
        ([], False),
    ],
    ids=["queue-rule", "other-rules", "no-rules"],
)
def test_native_queue_enabled_reads_the_branch_rules(
    rules: list[dict[str, Any]], expected: bool
) -> None:
    client, sent = _client(lambda r: httpx.Response(200, json=rules))

    assert client.native_queue_enabled("acme/app", "main") is expected
    [request] = sent
    assert (request.method, request.url.path) == ("GET", "/repos/acme/app/rules/branches/main")


def test_native_queue_enabled_raises_a_typed_error_when_the_host_errs() -> None:
    client, _ = _client(lambda r: httpx.Response(404, json={"message": "Not Found"}))

    with pytest.raises(GitHubError) as error:
        client.native_queue_enabled("acme/app", "main")

    assert error.value.status_code == 404


# --------------------------------------------------------------------------- #
# Criterion 2: add, remove and read, one request each                          #
# --------------------------------------------------------------------------- #


def test_enqueue_sends_one_mutation_with_the_expected_head() -> None:
    client, sent = _client(_graphql({"enqueuePullRequest": {"mergeQueueEntry": {"id": "MQE_1"}}}))

    client.enqueue_pr(PR_ID, expected_head=HEAD, repo="acme/app")

    [request] = sent
    assert (request.method, request.url.path) == ("POST", "/graphql")
    body = json.loads(request.content)
    assert "enqueuePullRequest" in body["query"]
    assert body["variables"] == {"id": PR_ID, "head": HEAD}


def test_dequeue_sends_one_mutation() -> None:
    client, sent = _client(_graphql({"dequeuePullRequest": {"mergeQueueEntry": {"id": "MQE_1"}}}))

    client.dequeue_pr(PR_ID, repo="acme/app")

    [request] = sent
    body = json.loads(request.content)
    assert "dequeuePullRequest" in body["query"]
    assert body["variables"] == {"id": PR_ID}


@pytest.mark.parametrize("call", ["enqueue", "dequeue"])
def test_a_refused_mutation_raises_the_typed_refusal(call: str) -> None:
    client, sent = _client(
        lambda r: httpx.Response(
            200, json={"data": None, "errors": [{"message": "Head sha didn't match expected"}]}
        )
    )

    with pytest.raises(GitHubRefusedError, match="Head sha didn't match"):
        if call == "enqueue":
            client.enqueue_pr(PR_ID, expected_head=HEAD, repo="acme/app")
        else:
            client.dequeue_pr(PR_ID, repo="acme/app")
    assert len(sent) == 1


def _pr(**fields: Any) -> dict[str, Any]:
    pr = {
        "id": PR_ID,
        "state": "OPEN",
        "merged": False,
        "headRefOid": HEAD,
        "mergeCommit": None,
        "mergeQueueEntry": None,
        "timelineItems": {"nodes": []},
    }
    return {"repository": {"pullRequest": {**pr, **fields}}}


@pytest.mark.parametrize(
    ("pr", "expected"),
    [
        (
            _pr(mergeQueueEntry={"state": "AWAITING_CHECKS"}),
            {"state": "queued", "commit": None, "reason": None, "open": True},
        ),
        (
            _pr(state="MERGED", merged=True, mergeCommit={"oid": "m" * 40}),
            {"state": "integrated", "commit": "m" * 40, "reason": None, "open": False},
        ),
        (
            _pr(timelineItems={"nodes": [{"reason": "CI_FAILURE"}]}),
            {"state": "removed", "commit": None, "reason": "CI_FAILURE", "open": True},
        ),
    ],
    ids=["queued", "integrated", "removed"],
)
def test_merge_queue_state_reads_one_pull_request(
    pr: dict[str, Any], expected: dict[str, Any]
) -> None:
    client, sent = _client(_graphql(pr))

    state = client.merge_queue_state("acme/app", 7)

    assert {k: state[k] for k in expected} == expected
    assert (state["id"], state["head"]) == (PR_ID, HEAD)
    [request] = sent
    assert json.loads(request.content)["variables"] == {"owner": "acme", "name": "app", "number": 7}


def test_graphql_on_enterprise_goes_to_its_graphql_endpoint() -> None:
    client, sent = _client(_graphql(_pr()), base_url="https://ghe.acme.test/api/v3")

    client.merge_queue_state("acme/app", 7)

    assert str(sent[0].url) == "https://ghe.acme.test/api/graphql"
