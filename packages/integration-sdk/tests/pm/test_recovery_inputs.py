"""#380 adapter inputs: stable delivery ids and changed-since listing.

* Jira, Linear and GitLab deliveries use the provider's stable delivery id
  when the header is present, and fall back to the old synthesised id.
* Jira, Linear, GitLab and GitHub Issues list only items changed since a
  time; every other adapter refuses it before any request.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from scf_integrations.github import GitHubClient
from scf_integrations.pm.errors import ProviderError
from scf_integrations.pm.github_issues.adapter import GitHubIssuesAdapter

SINCE = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)

_JIRA_BODY = json.dumps(
    {"webhookEvent": "jira:issue_updated", "issue": {"id": "10001", "key": "ENG-1"}}
).encode()
_LINEAR_BODY = json.dumps(
    {"action": "update", "type": "Issue", "webhookId": "wh", "data": {"id": "uuid-1"}}
).encode()
_GITLAB_BODY = json.dumps(
    {"object_kind": "issue", "object_attributes": {"action": "update", "iid": 42}}
).encode()


def test_jira_uses_the_atlassian_delivery_id_namespaced_by_connection(jira_adapter) -> None:
    first = jira_adapter.parse_webhook(_JIRA_BODY, {"X-Atlassian-Webhook-Identifier": "777"})
    retry = jira_adapter.parse_webhook(_JIRA_BODY, {"X-Atlassian-Webhook-Identifier": "777"})
    assert first.delivery_id == retry.delivery_id == f"jira:{jira_adapter.ctx.connection_id}:777"
    # Without the header the old body-and-minute id stays.
    assert jira_adapter.parse_webhook(_JIRA_BODY, {}).delivery_id.count(":") == 1


def test_linear_uses_the_linear_delivery_header(linear_adapter) -> None:
    event = linear_adapter.parse_webhook(_LINEAR_BODY, {"Linear-Delivery": "d-1"})
    assert event.delivery_id == "linear:d-1"
    assert linear_adapter.parse_webhook(_LINEAR_BODY, {}).delivery_id.startswith("wh:")


def test_gitlab_prefers_the_idempotency_key(gitlab_adapter) -> None:
    headers = {"Idempotency-Key": "idem-1", "X-Gitlab-Event-UUID": "event-1"}
    assert gitlab_adapter.parse_webhook(_GITLAB_BODY, headers).delivery_id == "idem-1"
    assert (
        gitlab_adapter.parse_webhook(_GITLAB_BODY, {"X-Gitlab-Event-UUID": "event-1"}).delivery_id
        == "event-1"
    )


async def test_jira_lists_changed_since_on_jiras_clock(jira_adapter, jira_transport) -> None:
    assert jira_adapter.supports_changed_since
    await jira_adapter.list_external(updated_since=datetime.now(UTC) - timedelta(minutes=30))
    jql = jira_transport.call_log[-1]["params"]["jql"]
    assert 'AND updated >= "-31m"' in jql
    assert jql.endswith("ORDER BY updated ASC")


async def test_linear_lists_changed_since(linear_adapter, linear_transport) -> None:
    assert linear_adapter.supports_changed_since
    await linear_adapter.list_external(updated_since=SINCE)
    variables = linear_transport.call_log[-1]["json"]["variables"]
    assert variables["filter"] == {"updatedAt": {"gte": SINCE.isoformat()}}


async def test_gitlab_lists_changed_since(gitlab_adapter, gitlab_transport) -> None:
    assert gitlab_adapter.supports_changed_since
    await gitlab_adapter.list_external(updated_since=SINCE)
    params = gitlab_transport.call_log[-1]["params"]
    assert params["updated_after"] == SINCE.isoformat()
    assert (params["order_by"], params["sort"]) == ("updated_at", "asc")


async def test_github_issues_lists_changed_since(github_issues_ctx) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=[])

    with GitHubClient(transport=httpx.MockTransport(handler)) as client:
        adapter = GitHubIssuesAdapter(client, github_issues_ctx)
        assert adapter.supports_changed_since
        await adapter.list_external(updated_since=SINCE)
    params = requests[0].url.params
    assert params["since"] == SINCE.isoformat()
    assert (params["sort"], params["direction"]) == ("updated", "asc")


@pytest.mark.parametrize(
    "fixture",
    [
        "asana_adapter",
        "monday_adapter",
        "github_projects_adapter",
        "clickup_adapter",
        "trello_adapter",
        "generic_adapter",
    ],
)
async def test_other_adapters_report_changed_since_unsupported(
    fixture: str, request: pytest.FixtureRequest
) -> None:
    adapter = request.getfixturevalue(fixture)
    assert not adapter.supports_changed_since
    with pytest.raises(ProviderError, match="cannot list items changed since"):
        await adapter.list_external(updated_since=SINCE)
