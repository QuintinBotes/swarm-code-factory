"""Board-route models (#373): targets, roles and the keys a match may test."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from scf_contracts.pm import RouteMatch, RouteRole, RouteSpec


def target(role: str = "primary", **extra: object) -> dict[str, object]:
    return {"repository_connection_id": str(uuid.uuid4()), "role": role, **extra}


def test_a_route_has_a_priority_a_match_and_targets_with_role_and_base_branch() -> None:
    spec = RouteSpec.model_validate(
        {
            "priority": 3,
            "match": {"labels": ["api"]},
            "targets": [target(base_branch="release"), target("secondary")],
        }
    )
    assert [t.role for t in spec.targets] == [RouteRole.primary, RouteRole.secondary]
    assert (spec.targets[0].base_branch, spec.targets[1].base_branch) == ("release", None)


@pytest.mark.parametrize(
    "targets",
    [
        [],
        [target("secondary")],
        [target(), target()],
        [target("secondary"), target("secondary")],
    ],
    ids=["none", "no-primary", "two-primaries", "only-secondaries"],
)
def test_a_route_has_exactly_one_primary_target(targets: list[dict[str, object]]) -> None:
    with pytest.raises(ValidationError):
        RouteSpec.model_validate({"priority": 0, "targets": targets})


def test_a_route_names_a_repository_once() -> None:
    same = target()
    with pytest.raises(ValidationError, match="once"):
        RouteSpec.model_validate({"priority": 0, "targets": [same, {**same, "role": "secondary"}]})


@pytest.mark.parametrize(
    "match",
    [
        {"labels": ["a", "b"]},
        {"jira_component": "Backend"},
        {"linear_team": "ENG"},
        {"linear_project": "Platform"},
        {"project_field": {"field": "Repo", "value": "api"}},
        {"repository": "acme/api"},
        {},
    ],
)
def test_a_match_tests_one_of_the_known_keys_or_nothing(match: dict[str, object]) -> None:
    assert RouteMatch.model_validate(match).model_dump(exclude_defaults=True) == match


@pytest.mark.parametrize(
    "match",
    [
        {"title": "api"},
        {"repo": "acme/api"},
        {"project_field": {"field": "Repo", "value": "api", "regex": ".*"}},
    ],
)
def test_an_unknown_match_key_is_refused(match: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        RouteMatch.model_validate(match)
