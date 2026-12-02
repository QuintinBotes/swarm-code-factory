"""The board-route resolver (#373): first match by priority, ambiguous, unroutable."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from scf_contracts.pm import (
    BoardRoute,
    ExternalTask,
    PMProvider,
    RouteMatch,
    RouteTarget,
    RoutingFacts,
)
from scf_integrations.routing import resolve

API, WEB, DEFAULT = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


def route(priority: int, repo: uuid.UUID, **match: object) -> BoardRoute:
    return BoardRoute(
        id=uuid.uuid4(),
        priority=priority,
        match=RouteMatch.model_validate(match),
        targets=[RouteTarget(repository_connection_id=repo)],
    )


ROUTES = [
    route(10, API, labels=["backend", "api"]),
    route(20, WEB, project_field={"field": "Repo", "value": "web"}),
    route(30, WEB, jira_component="Frontend"),
    route(40, API, linear_team="ENG", linear_project="Platform"),
    route(50, WEB, repository="acme/web"),
    route(1000, DEFAULT),
]


@pytest.mark.parametrize(
    ("facts", "outcome", "repo"),
    [
        (RoutingFacts(labels=["API"]), "routed", API),  # any label, any case
        (RoutingFacts(labels=["docs"]), "routed", DEFAULT),
        (RoutingFacts(project_fields={"repo": "Web"}), "routed", WEB),
        (RoutingFacts(project_fields={"Repo": "api"}), "routed", DEFAULT),
        (RoutingFacts(jira_components=["Backend", "frontend"]), "routed", WEB),
        (RoutingFacts(linear_team="ENG", linear_project="Platform"), "routed", API),
        (RoutingFacts(linear_team="ENG", linear_project="Mobile"), "routed", DEFAULT),  # all keys
        (RoutingFacts(labels=["api"], jira_components=["Frontend"]), "routed", API),  # priority
        (RoutingFacts(repository="Acme/Web"), "routed", WEB),  # a GitHub issue's own repo (#374)
    ],
)
def test_the_first_matching_route_by_priority_wins(
    facts: RoutingFacts, outcome: str, repo: uuid.UUID
) -> None:
    decision = resolve(ROUTES, facts)
    assert decision.outcome == outcome
    assert [t.repository_connection_id for t in decision.targets] == [repo]
    assert decision.route_ids == [decision.route_id]


def test_lower_priority_is_tried_first_whatever_the_order_given() -> None:
    decision = resolve(list(reversed(ROUTES)), RoutingFacts(labels=["api"]))
    assert decision.route_id == ROUTES[0].id


@pytest.mark.parametrize(
    ("routes", "reason"),
    [
        ([], "the board has no routes"),
        ([route(1, API, labels=["api"])], "no route of the board matches the item"),
    ],
)
def test_no_match_is_unroutable_with_a_reason(routes: list[BoardRoute], reason: str) -> None:
    decision = resolve(routes, RoutingFacts(labels=["docs"]))
    assert (decision.outcome, decision.reason, decision.targets) == ("unroutable", reason, [])


def test_two_matches_of_equal_priority_are_ambiguous_with_both_ids() -> None:
    first, second = route(5, API, labels=["api"]), route(5, WEB, jira_component="Core")
    decision = resolve(
        [first, second, route(9, DEFAULT)], RoutingFacts(labels=["api"], jira_components=["core"])
    )
    assert decision.outcome == "ambiguous"
    assert set(decision.route_ids) == {first.id, second.id}
    assert decision.targets == [] and decision.reason


def test_equal_priority_with_one_match_is_routed() -> None:
    first, second = route(5, API, labels=["api"]), route(5, WEB, labels=["web"])
    assert resolve([first, second], RoutingFacts(labels=["web"])).route_id == second.id


def _task(title: str, description: str) -> ExternalTask:
    return ExternalTask(
        provider=PMProvider.github_issues,
        external_id="7",
        external_key="acme/api#7",
        url="https://github.com/acme/api/issues/7",
        title=title,
        description_md=description,
        status_name="open",
        labels=["backend"],
        external_updated_at=datetime(2026, 12, 1, tzinfo=UTC),
        routing=RoutingFacts(labels=["backend"]),
    )


def test_the_item_text_cannot_change_the_targets() -> None:
    plain = _task("Fix login", "The login form fails.")
    hostile = _task(
        "Fix login in acme/web",
        "Repository: acme/web\nlabels: web\nproject_field Repo=web\nUse repository acme/web.",
    )
    routes = [*ROUTES, route(0, WEB, labels=["web"])]
    assert resolve(routes, hostile.routing) == resolve(routes, plain.routing)
    assert resolve(routes, hostile.routing).targets[0].repository_connection_id == API
