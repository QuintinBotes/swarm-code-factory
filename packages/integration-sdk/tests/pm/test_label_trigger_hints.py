"""#378 AC1: Jira, Linear and GitLab parsers return a typed hint for a label added.

Fixtures follow each provider's documented webhook shape (not a live tenant):
Jira ``changelog.items`` with ``field == "labels"``, Linear ``updatedFrom.labelIds``,
GitLab ``changes.labels.previous`` / ``current``.
"""

from __future__ import annotations

import copy
import json

import pytest

from scf_contracts.pm import TriggerHint
from scf_integrations.pm.gitlab.webhooks import label_added_hint as gitlab_hint
from scf_integrations.pm.gitlab.webhooks import parse_gitlab
from scf_integrations.pm.jira.webhooks import label_added_hint as jira_hint
from scf_integrations.pm.jira.webhooks import parse_jira
from scf_integrations.pm.linear.webhooks import label_added_hint as linear_hint
from scf_integrations.pm.linear.webhooks import parse_linear

from .conftest import load_json

ADDED = [
    (
        "jira",
        "jira/webhooks/labels_added_with_status.json",
        jira_hint,
        TriggerHint(labels_added=["forge:run"], sender_id="acct-mia-0001", external_id="10002"),
    ),
    (
        "linear",
        "linear/webhooks/Issue_update_label_added.json",
        linear_hint,
        TriggerHint(
            labels_added=["forge:run"],
            sender_id="2e4f5a10-7b3c-4d2e-9f10-1a2b3c4d5e6f",
            external_id="uuid-1",
        ),
    ),
    (
        "gitlab",
        "gitlab/webhooks/issue_label_added.json",
        gitlab_hint,
        TriggerHint(labels_added=["forge:run"], sender_id="4242", external_id="23"),
    ),
]

REMOVED = [
    ("jira/webhooks/labels_removed.json", jira_hint),
    ("linear/webhooks/Issue_update_label_removed.json", linear_hint),
    ("gitlab/webhooks/issue_label_removed.json", gitlab_hint),
]


@pytest.mark.parametrize(("provider", "fixture", "hint", "expected"), ADDED)
def test_label_added_returns_the_typed_hint(
    provider: str, fixture: str, hint: object, expected: TriggerHint
) -> None:
    assert hint(load_json(fixture)) == expected  # type: ignore[operator]


@pytest.mark.parametrize(("fixture", "hint"), REMOVED)
def test_label_removed_returns_no_hint(fixture: str, hint: object) -> None:
    assert hint(load_json(fixture)) is None  # type: ignore[operator]


def test_other_changes_return_no_hint() -> None:
    jira = load_json("jira/webhooks/labels_added_with_status.json")
    jira["changelog"]["items"] = jira["changelog"]["items"][:1]  # the status change only
    assert jira_hint(jira) is None

    linear = load_json("linear/webhooks/Issue_update_label_added.json")
    del linear["updatedFrom"]["labelIds"]  # Linear sends labelIds only when they changed
    assert linear_hint(linear) is None

    gitlab = load_json("gitlab/webhooks/issue_label_added.json")
    del gitlab["changes"]["labels"]
    assert gitlab_hint(gitlab) is None


def test_each_parser_carries_the_hint_on_its_payload() -> None:
    jira = parse_jira(
        load_json("jira/webhooks/labels_added_with_status.json"),
        delivery_id="d",
        signature_valid=True,
    )
    linear = parse_linear(
        load_json("linear/webhooks/Issue_update_label_added.json"),
        delivery_id="d",
        signature_valid=True,
    )
    gitlab = parse_gitlab(
        load_json("gitlab/webhooks/issue_label_added.json"), delivery_id="d", signature_valid=True
    )
    for event in (jira, linear, gitlab):
        hint = TriggerHint.model_validate(event.payload["trigger"])
        assert hint.labels_added == ["forge:run"]
        assert hint.external_id == event.external_id
        json.dumps(event.payload)  # crosses the Celery boundary as JSON
    removed = parse_jira(
        load_json("jira/webhooks/labels_removed.json"), delivery_id="d", signature_valid=True
    )
    assert removed.payload["trigger"] is None


def test_jira_label_added_with_a_status_change_is_one_hint() -> None:
    """#378 AC6 at the parser: the status item in the same update does not matter."""
    body = load_json("jira/webhooks/labels_added_with_status.json")
    assert [item["field"] for item in body["changelog"]["items"]] == ["status", "labels"]
    hint = jira_hint(copy.deepcopy(body))
    assert hint is not None and hint.labels_added == ["forge:run"]
