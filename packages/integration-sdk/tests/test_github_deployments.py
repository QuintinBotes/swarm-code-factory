"""``GitHubClient`` deploys through Deployments and Actions (#612); no live GitHub call."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from scf_integrations import GitHubClient, GitHubError


class GitHub:
    """Answers from ``answers`` by ``METHOD path``, and records each request's body."""

    def __init__(self, answers: dict[str, httpx.Response]) -> None:
        self.answers = answers
        self.sent: list[tuple[str, Any]] = []
        self.client = GitHubClient(token="ghs_test", transport=httpx.MockTransport(self._serve))

    def _serve(self, request: httpx.Request) -> httpx.Response:
        route = f"{request.method} {request.url.raw_path.decode().partition('?')[0]}"
        self.sent.append((route, json.loads(request.content) if request.content else None))
        return self.answers[route]


def test_a_deployment_is_created_without_merging_into_its_commit() -> None:
    github = GitHub({"POST /repos/org/api/deployments": httpx.Response(201, json={"id": 9})})

    created = github.client.create_deployment(
        "github.com/org/api", ref="abc123", environment="production", payload={}
    )

    assert created["id"] == 9
    assert github.sent[0][1] == {
        "ref": "abc123",
        "environment": "production",
        "payload": {},
        "auto_merge": False,
    }


_FILE, _REPO = "GET /repos/org/api/contents/.forge/policy.yaml", "GET /repos/org/api"


@pytest.mark.parametrize(
    ("answers", "content"),
    [
        (
            {_FILE: httpx.Response(200, json={"encoding": "base64", "content": "YTog\nMQ=="})},
            b"a: 1",
        ),
        ({_FILE: httpx.Response(404), _REPO: httpx.Response(200, json={})}, None),
    ],
)
def test_a_file_is_read_from_the_default_branch(
    answers: dict[str, httpx.Response], content: bytes | None
) -> None:
    client = GitHub(answers).client
    assert client.default_branch_file("github.com/org/api", ".forge/policy.yaml") == content


@pytest.mark.parametrize(
    "answers",
    [
        {_FILE: httpx.Response(404), _REPO: httpx.Response(404)},
        {_FILE: httpx.Response(403)},
        {_FILE: httpx.Response(200, json=[{"name": "a file in a directory"}])},
        {_FILE: httpx.Response(200, json={"type": "symlink", "target": "policy.yaml"})},
    ],
)
def test_a_file_that_cannot_be_read_is_not_a_missing_one(
    answers: dict[str, httpx.Response],
) -> None:
    with pytest.raises(GitHubError):
        GitHub(answers).client.default_branch_file("org/api", ".forge/policy.yaml")


_COMPARE = "GET /repos/org/api/compare/release/2...abc"


@pytest.mark.parametrize(
    ("answer", "on_it"),
    [
        (httpx.Response(200, json={"ahead_by": 0, "behind_by": 3}), True),
        (httpx.Response(200, json={"ahead_by": 1, "behind_by": 0}), False),
        (httpx.Response(404), False),
    ],
)
def test_a_commit_is_on_the_default_branch_when_it_adds_nothing_to_it(
    answer: httpx.Response, on_it: bool
) -> None:
    repo = httpx.Response(200, json={"default_branch": "release/2"})
    client = GitHub({_REPO: repo, _COMPARE: answer}).client
    assert client.on_default_branch("github.com/org/api", "abc") is on_it


@pytest.mark.parametrize(
    "answers",
    [
        {_REPO: httpx.Response(404)},
        {
            _REPO: httpx.Response(200, json={"default_branch": "release/2"}),
            _COMPARE: httpx.Response(500),
        },
    ],
)
def test_a_commit_that_cannot_be_compared_is_an_error(answers: dict[str, httpx.Response]) -> None:
    with pytest.raises(GitHubError):
        GitHub(answers).client.on_default_branch("org/api", "abc")


@pytest.mark.parametrize(
    ("statuses", "state"),
    [([], "pending"), ([{"state": "in_progress"}], "in_progress"), ([{"state": "error"}], "error")],
)
def test_a_deployment_has_its_newest_status(statuses: list[dict[str, str]], state: str) -> None:
    github = GitHub(
        {"GET /repos/org/api/deployments/9/statuses": httpx.Response(200, json=statuses)}
    )

    assert github.client.get_deployment_status("org/api", "9")["state"] == state


RUN = {"workflow_run_id": 7, "html_url": "https://github.test/run/7"}
DISPATCH = "POST /repos/org/api/actions/workflows/deploy.yml/dispatches"


@pytest.mark.parametrize(("ref", "sent_ref"), [("v2", "v2"), (None, "trunk")])
def test_a_dispatch_names_its_run_and_defaults_to_the_default_branch(
    ref: str | None, sent_ref: str
) -> None:
    github = GitHub(
        {
            "GET /repos/org/api": httpx.Response(200, json={"default_branch": "trunk"}),
            DISPATCH: httpx.Response(200, json=RUN),
        }
    )

    run = github.client.dispatch_workflow(
        "org/api", workflow_file="deploy.yml", ref=ref, inputs={"commit_sha": "abc123"}
    )

    assert run == {"id": 7, "html_url": "https://github.test/run/7"}
    assert github.sent[-1] == (
        DISPATCH,
        {"ref": sent_ref, "inputs": {"commit_sha": "abc123"}, "return_run_details": True},
    )


def test_a_dispatch_answered_with_no_run_has_no_id() -> None:
    github = GitHub({DISPATCH: httpx.Response(204)})

    run = github.client.dispatch_workflow(
        "org/api", workflow_file="deploy.yml", ref="main", inputs={}
    )

    assert run["id"] is None


def test_a_run_is_read_by_its_number_and_a_refusal_raises() -> None:
    github = GitHub({"GET /repos/org/api/actions/runs/7": httpx.Response(403, json={})})

    with pytest.raises(GitHubError):
        github.client.get_workflow_run("org/api", "7")
    with pytest.raises(ValueError, match="invalid literal"):
        github.client.get_workflow_run("org/api", "../../other")
