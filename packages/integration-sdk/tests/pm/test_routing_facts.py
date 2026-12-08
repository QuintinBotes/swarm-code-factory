"""Each routed adapter fills ``ExternalTask.routing`` from what it already fetches (#373)."""

from __future__ import annotations

from typing import Any

import pytest

from scf_contracts.pm import RoutingFacts
from scf_integrations.pm.github_issues.adapter import GitHubIssuesAdapter
from scf_integrations.pm.github_projects.adapter import GitHubProjectsAdapter
from scf_integrations.pm.jira.adapter import JiraAdapter
from scf_integrations.pm.linear.adapter import LinearAdapter

from .conftest import JIRA_API, load_json, ok


@pytest.fixture
def jira_records(jira_records: dict[tuple[str, str], Any]) -> dict[tuple[str, str], Any]:
    issue = load_json("jira/get_issue.json")
    issue["fields"]["components"] = [{"id": "1", "name": "Backend"}, {"id": "2", "name": "API"}]
    return {**jira_records, ("GET", f"{JIRA_API}/issue/10001"): ok(issue)}


@pytest.fixture
def linear_records(linear_records: dict[tuple[str, str], Any]) -> dict[tuple[str, str], Any]:
    body = load_json("linear/issue_query.json")
    body["data"]["issue"]["team"] = {"key": "PLAT"}
    body["data"]["issue"]["project"] = {"name": "Payments"}
    return {**linear_records, ("POST", "Issue"): ok(body)}


async def test_jira_fills_labels_and_components(jira_adapter: JiraAdapter) -> None:
    task = await jira_adapter.fetch_external("10001")
    assert task.routing.jira_components == ["Backend", "API"]
    assert task.routing.labels == task.labels


async def test_linear_fills_team_and_project(linear_adapter: LinearAdapter) -> None:
    task = await linear_adapter.fetch_external("uuid-1")
    assert task.routing == RoutingFacts(
        labels=["backend"], linear_team="PLAT", linear_project="Payments"
    )


def test_linear_without_a_team_on_the_issue_uses_the_connections_team(
    linear_adapter: LinearAdapter,
) -> None:
    issue = load_json("linear/issue_query.json")["data"]["issue"]
    assert linear_adapter._issue_to_external(issue).routing.linear_team == "ENG"


async def test_github_issues_fills_labels_and_its_repository(
    github_issues_adapter: GitHubIssuesAdapter,
) -> None:
    task = await github_issues_adapter.fetch_external("42")
    assert task.labels
    assert task.routing.labels == task.labels
    assert task.routing.repository == "acme/widgets"  # the connection's, not the issue text's


async def test_github_projects_fills_single_select_values(
    github_projects_adapter: GitHubProjectsAdapter,
) -> None:
    task = await github_projects_adapter.fetch_external("PVTI_1")
    assert task.routing.project_fields == {"Status": "In Progress", "Priority": "High"}
