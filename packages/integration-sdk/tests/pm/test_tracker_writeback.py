"""#379: Jira, Linear and GitLab adapters write run state back to the issue.

Against the recorded fake transports, each adapter sends the provider's
documented requests for a comment, a status change and a pull request link, and
the exact body SCF writes comes back through each tracker's webhook as an echo.
"""

from __future__ import annotations

import json
import uuid

import pytest

from scf_contracts.pm import StatusCategory
from scf_integrations.pm import FixturePMTransport
from scf_integrations.pm.errors import NoTransition
from scf_integrations.pm.jira import mapping as jira_mapping
from scf_integrations.pm.jira.adapter import JiraAdapter
from scf_integrations.pm.jira.client import JiraClient
from scf_integrations.pm.sync_engine import render_run_comment

from .conftest import GITLAB_API, JIRA_API, JIRA_BASE, load_json, ok

RUN_ID = uuid.UUID("12345678-1234-1234-1234-1234567890ab")
PR = "https://github.com/acme/widgets/pull/7"
BODY = f"SCF run `{RUN_ID}` finished with state **succeeded**.\n\nPull request: {PR}"


def _calls(transport, method: str) -> list[dict]:
    return [call for call in transport.call_log if call["method"] == method]


# --- Jira --------------------------------------------------------------------- #


async def test_jira_comment_transition_and_link(jira_adapter, jira_transport) -> None:
    jira_transport.add("POST", f"{JIRA_API}/issue/10001/comment", ok({"id": "9001"}))
    jira_transport.add("POST", f"{JIRA_API}/issue/10001/remotelink", ok({"id": 1}))

    assert await jira_adapter.comment_external("10001", BODY) == "9001"
    task = await jira_adapter.transition_external("10001", StatusCategory.completed)
    await jira_adapter.link_pull_request("10001", PR, RUN_ID)

    posts = _calls(jira_transport, "POST")
    assert posts[0]["url"].endswith("/issue/10001/comment")
    assert posts[0]["json"] == {"body": jira_mapping.markdown_to_adf(BODY)}  # REST v3: ADF
    # Read the issue's own transitions, then post the id of the one into "done".
    assert _calls(jira_transport, "GET")[0]["url"].endswith("/issue/10001/transitions")
    assert posts[1]["json"] == {"transition": {"id": "31"}}
    assert task.external_id == "10001"
    # A remote link keyed on the URL: Jira updates the link with the same globalId.
    assert posts[2]["url"].endswith("/issue/10001/remotelink")
    assert posts[2]["json"]["globalId"] == PR
    assert posts[2]["json"]["object"]["url"] == PR


async def test_jira_without_a_transition_into_the_category_changes_nothing(jira_ctx) -> None:
    """#379 AC2: no transition reaches the category: NoTransition, no POST."""
    transport = FixturePMTransport(
        {
            ("GET", f"{JIRA_API}/issue/10001/transitions"): ok(
                {"transitions": [{"id": "11", "to": {"statusCategory": {"key": "new"}}}]}
            )
        }
    )
    adapter = JiraAdapter(JiraClient(transport, base_url=JIRA_BASE), jira_ctx)

    with pytest.raises(NoTransition):
        await adapter.transition_external("10001", StatusCategory.completed)
    assert _calls(transport, "POST") == []


# --- Linear ------------------------------------------------------------------- #


async def test_linear_comment_transition_and_link(linear_adapter, linear_transport) -> None:
    linear_transport.add(
        "POST",
        "CommentCreate",
        ok({"data": {"commentCreate": {"success": True, "comment": {"id": "c-1"}}}}),
    )
    linear_transport.add(
        "POST",
        "AttachmentCreate",
        ok({"data": {"attachmentCreate": {"success": True, "attachment": {"id": "a-1"}}}}),
    )

    assert await linear_adapter.comment_external("uuid-1", BODY) == "c-1"
    await linear_adapter.transition_external("uuid-1", StatusCategory.started)
    await linear_adapter.link_pull_request("uuid-1", PR, RUN_ID)

    by_op = {
        call["json"]["query"].split("(")[0].split()[-1]: call["json"]["variables"]
        for call in linear_transport.call_log
    }
    assert by_op["CommentCreate"] == {"input": {"issueId": "uuid-1", "body": BODY}}
    assert by_op["IssueUpdate"] == {"id": "uuid-1", "input": {"stateId": "st-2"}}
    # Linear keeps one attachment per issue and URL: a repeat updates it.
    assert by_op["AttachmentCreate"] == {
        "input": {"issueId": "uuid-1", "url": PR, "title": f"Pull request {PR}"}
    }


# --- GitLab ------------------------------------------------------------------- #


async def test_gitlab_comment_transition_and_link(gitlab_adapter, gitlab_transport) -> None:
    notes = f"{GITLAB_API}/projects/701/issues/42/notes"
    gitlab_transport.add("POST", notes, [ok({"id": 501}), ok({"id": 502})])

    assert await gitlab_adapter.comment_external("42", BODY) == "501"
    await gitlab_adapter.transition_external("42", StatusCategory.completed)
    await gitlab_adapter.link_pull_request("42", PR, RUN_ID)

    posts = _calls(gitlab_transport, "POST")
    assert posts[0]["json"] == {"body": BODY}
    # Only the status label changes; other labels stay, and the issue closes.
    assert _calls(gitlab_transport, "PUT")[0]["json"] == {
        "labels": "Priority: High,backend,Done",
        "state_event": "close",
    }
    # GitLab issues link only to issues: the link is a note carrying the run marker.
    assert PR in posts[1]["json"]["body"]
    assert f"forge:run:{RUN_ID}" in posts[1]["json"]["body"]


# --- Echo suppression (AC3) --------------------------------------------------- #


def _echo(provider: str, adapter, transport) -> tuple[bytes, dict[str, str]]:
    """Post SCF's exact body through the adapter, then build the webhook it causes."""
    body = render_run_comment(adapter, BODY, RUN_ID)
    if provider == "github_issues":
        payload = load_json("github_issues/issue_comment.json")
        payload["comment"]["body"] = body  # GitHub keeps the markdown as posted
        return json.dumps(payload).encode(), {"x-github-event": "issue_comment"}
    import asyncio

    asyncio.run(adapter.comment_external("42" if provider == "gitlab" else "10001", body))
    posted = _calls(transport, "POST")[-1]["json"]
    if provider == "jira":
        return json.dumps(
            {
                "webhookEvent": "comment_created",
                "issue": {"id": "10001", "key": "ENG-1"},
                "comment": {"id": "9001", "body": posted["body"]},  # the ADF it was sent
            }
        ).encode(), {}
    if provider == "linear":
        sent = posted["variables"]["input"]["body"]
        return json.dumps(
            {"action": "create", "type": "Comment", "data": {"id": "c-1", "body": sent}}
        ).encode(), {}
    return json.dumps(
        {
            "object_kind": "note",
            "object_attributes": {"id": 501, "note": posted["body"], "noteable_type": "Issue"},
            "issue": {"iid": 42},
        }
    ).encode(), {}


@pytest.mark.parametrize("provider", ["github_issues", "jira", "linear", "gitlab"])
def test_scf_own_comment_comes_back_as_an_echo(provider: str, request) -> None:
    adapter = request.getfixturevalue(f"{provider}_adapter")
    transport = None
    if provider != "github_issues":
        transport = request.getfixturevalue(f"{provider}_transport")
        replies = {
            "jira": ("POST", f"{JIRA_API}/issue/10001/comment", ok({"id": "9001"})),
            "linear": (
                "POST",
                "CommentCreate",
                ok({"data": {"commentCreate": {"comment": {"id": "c-1"}}}}),
            ),
            "gitlab": ("POST", f"{GITLAB_API}/projects/701/issues/42/notes", ok({"id": 501})),
        }
        transport.add(*replies[provider])

    raw, headers = _echo(provider, adapter, transport)

    assert adapter.parse_webhook(raw, headers).payload["forge_run_marker"] == str(RUN_ID)


def test_a_person_s_comment_is_not_an_echo(jira_adapter, linear_adapter, gitlab_adapter) -> None:
    raw = {
        jira_adapter: {"webhookEvent": "comment_created", "comment": {"body": "Looks good"}},
        linear_adapter: {"type": "Comment", "data": {"id": "c-2", "body": "Looks good"}},
        gitlab_adapter: {"object_kind": "note", "object_attributes": {"note": "Looks good"}},
    }
    for adapter, payload in raw.items():
        event = adapter.parse_webhook(json.dumps(payload).encode(), {})
        assert event.payload["forge_run_marker"] is None
