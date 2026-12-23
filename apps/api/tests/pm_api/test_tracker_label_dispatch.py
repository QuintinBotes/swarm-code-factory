"""#378 at the API boundary: Jira, Linear and GitLab label triggers.

* A signed label-added delivery hands the parser's typed trigger hint to the
  worker, as GitHub Issues deliveries always did (the worker decides dispatch).
* ``allowed_senders`` must be the provider's stable user id: a display name or
  an email is refused with 422 on create and on patch.
"""

from __future__ import annotations

import json
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from scf_db.models.enums import PMDeliveryStatus
from scf_db.models.pm import PMWebhookDelivery
from scf_integrations.pm.linear.webhooks import sign_linear

from .conftest import SDK_FIXTURES, WORKSPACE_ID

JIRA_ACCOUNT = "acct-mia-0001"
LINEAR_USER = "2e4f5a10-7b3c-4d2e-9f10-1a2b3c4d5e6f"


def _create(client: TestClient, project_id: uuid.UUID, provider: str, **overrides) -> dict:
    payload = {
        "provider": provider,
        "name": f"{provider} board",
        "project_id": str(project_id),
        "external_project_key": "ENG",
        "external_base_url": "https://acme.atlassian.net" if provider == "jira" else None,
        "auth_type": "api_token",
        "api_token": "tok",
        **overrides,
    }
    return client.post("/integrations/pm/connections", json=payload)


def _secret(pm_service, vault, connection_id: str) -> str:
    conn = pm_service.get(WORKSPACE_ID, uuid.UUID(connection_id))
    return vault.get_secret(WORKSPACE_ID, uuid.UUID(conn.webhook_secret_ref))


def _delivery(provider: str, secret: str) -> tuple[bytes, dict[str, str]]:
    if provider == "jira":
        body = (SDK_FIXTURES / "jira/webhooks/labels_added_with_status.json").read_bytes()
        return body, {"X-Scf-PM-Secret": secret}
    if provider == "gitlab":
        body = (SDK_FIXTURES / "gitlab/webhooks/issue_label_added.json").read_bytes()
        return body, {"X-Gitlab-Token": secret}
    data = json.loads((SDK_FIXTURES / "linear/webhooks/Issue_update_label_added.json").read_text())
    data["webhookTimestamp"] = int(time.time() * 1000)
    body = json.dumps(data).encode()
    return body, {"Linear-Signature": sign_linear(secret, body)}


@pytest.mark.parametrize(
    ("provider", "sender"), [("jira", JIRA_ACCOUNT), ("linear", LINEAR_USER), ("gitlab", "4242")]
)
def test_a_label_added_delivery_hands_its_trigger_to_the_worker(
    client: TestClient, project_id, pm_service, vault, provider: str, sender: str
) -> None:
    conn = _create(client, project_id, provider)
    assert conn.status_code == 201, conn.text
    handed: list[dict | None] = []
    pm_service._enqueue_process_webhook = lambda row_id, payload=None: handed.append(payload)
    body, headers = _delivery(provider, _secret(pm_service, vault, conn.json()["id"]))

    resp = client.post(
        f"/integrations/pm/webhooks/{provider}/{conn.json()['id']}",
        content=body,
        headers={**headers, "Content-Type": "application/json"},
    )

    assert resp.status_code == (200 if provider == "linear" else 202), resp.text
    assert len(handed) == 1 and handed[0] is not None
    assert handed[0]["trigger"]["labels_added"] == ["scf:run"]
    assert handed[0]["trigger"]["sender_id"] == sender


@pytest.mark.parametrize(
    ("provider", "good", "bad"),
    [
        ("jira", [JIRA_ACCOUNT, "site:acct-ops-0002"], "Mia Krystof"),
        ("jira", [JIRA_ACCOUNT], "mia@example.com"),
        ("linear", [LINEAR_USER], "mia@example.com"),
        ("linear", [LINEAR_USER], "Mia"),
        ("gitlab", ["4242"], "mia"),
    ],
)
def test_allowed_senders_must_be_the_providers_user_id(
    client: TestClient, project_id, provider: str, good: list[str], bad: str
) -> None:
    created = _create(
        client, project_id, provider, dispatch={"enabled": True, "allowed_senders": [bad]}
    )
    assert created.status_code == 422, created.text
    assert "allowed_senders" in created.json()["detail"]

    created = _create(
        client, project_id, provider, dispatch={"enabled": True, "allowed_senders": good}
    )
    assert created.status_code == 201, created.text
    url = f"/integrations/pm/connections/{created.json()['id']}"
    patched = client.patch(url, json={"dispatch": {"allowed_senders": [*good, bad]}})
    assert patched.status_code == 422, patched.text
    assert client.get(url).json()["dispatch"]["allowed_senders"] == good


def test_github_issues_senders_stay_logins(client: TestClient, project_id) -> None:
    created = _create(
        client,
        project_id,
        "github_issues",
        external_project_key="acme/widgets",
        dispatch={"allowed_senders": ["octocat"]},
    )
    assert created.status_code == 201, created.text


# --- #379: SCF's own comment coming back is suppressed at intake ------------- #

RUN_ID = "12345678-1234-1234-1234-1234567890ab"


@pytest.mark.parametrize("provider", ["jira", "linear", "gitlab"])
def test_scf_own_comment_echo_is_suppressed_at_intake(
    client: TestClient, project_id, pm_service, vault, session_factory, enqueued, provider: str
) -> None:
    conn = _create(client, project_id, provider).json()
    secret = _secret(pm_service, vault, conn["id"])
    adf = {"type": "doc", "content": [{"type": "text", "text": f"scf:run:{RUN_ID}"}]}
    data = {
        "jira": {"webhookEvent": "comment_created", "comment": {"id": "1", "body": adf}},
        "linear": {
            "action": "create",
            "type": "Comment",
            "webhookTimestamp": int(time.time() * 1000),
            "data": {"id": "c-1", "body": f"Done.\n\n`scf:run:{RUN_ID}`"},
        },
        "gitlab": {
            "object_kind": "note",
            "object_attributes": {"id": 1, "note": f"Done.\n\n<!-- scf:run:{RUN_ID} -->"},
        },
    }[provider]
    body = json.dumps(data).encode()
    headers = {
        "jira": {"X-Scf-PM-Secret": secret},
        "linear": {"Linear-Signature": sign_linear(secret, body)},
        "gitlab": {"X-Gitlab-Token": secret},
    }[provider]

    resp = client.post(
        f"/integrations/pm/webhooks/{provider}/{conn['id']}",
        content=body,
        headers={**headers, "Content-Type": "application/json"},
    )

    assert resp.status_code == (200 if provider == "linear" else 202), resp.text
    with session_factory() as session:
        assert session.query(PMWebhookDelivery).one().status == PMDeliveryStatus.ECHO_SUPPRESSED
    assert enqueued == []
