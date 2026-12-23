"""A tracker connection's webhook also takes pushes to its repository (#948)."""

from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from scf_api.services import pushed_sync
from scf_db.models import KnowledgeSource, RepositoryConnection
from scf_db.models.enums import PMDeliveryStatus, RepoProvider
from scf_db.models.pm import PMWebhookDelivery
from scf_integrations import sign_github_payload

from .conftest import OTHER_WORKSPACE_ID, WORKSPACE_ID
from .test_tracker_label_dispatch import _create, _secret


@pytest.mark.parametrize("provider", ["gitlab", "github_issues"])
def test_a_push_syncs_the_workspaces_source_once_and_never_reaches_the_board(
    client: TestClient,
    project_id: uuid.UUID,
    pm_service,
    vault,
    session_factory,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
) -> None:
    queued: list[str] = []
    monkeypatch.setattr(pushed_sync, "enqueue_pushed_sync", lambda sid, _run: queued.append(sid))
    board: list[object] = []
    pm_service._enqueue_process_webhook = lambda *args: board.append(args)
    host = RepoProvider.GITLAB if provider == "gitlab" else RepoProvider.GITHUB
    server = "gitlab.example.com" if provider == "gitlab" else "github.com"
    sources = {}
    with session_factory() as s:
        for workspace_id in (WORKSPACE_ID, OTHER_WORKSPACE_ID):
            row = RepositoryConnection(
                workspace_id=workspace_id,
                provider=host,
                host=server,
                repo_id="1",
                name="acme/widgets",
            )
            s.add(row)
            s.flush()
            source = KnowledgeSource(
                workspace_id=workspace_id,
                kind="repo",
                name="w",
                uri="w",
                repository_connection_id=row.id,
            )
            s.add(source)
            s.flush()
            sources[workspace_id] = str(source.id)
        s.commit()
    conn = _create(client, project_id, provider, external_project_key="acme/widgets").json()["id"]
    secret = _secret(pm_service, vault, conn)
    push = {"ref": "refs/heads/main", "after": "a" * 40}
    if provider == "gitlab":
        url = "https://gitlab.example.com/acme/widgets"
        body = json.dumps({"object_kind": "push", "project": {"web_url": url}, **push}).encode()
        headers = {"X-Gitlab-Token": secret}
    else:
        url = "https://github.com/acme/widgets"
        body = json.dumps({"repository": {"html_url": url}, **push}).encode()
        headers = {
            "X-Hub-Signature-256": sign_github_payload(secret, body),
            "X-GitHub-Event": "push",
        }

    for _ in range(2):  # the second is a replay
        resp = client.post(
            f"/integrations/pm/webhooks/{provider}/{conn}", content=body, headers=headers
        )
        assert resp.status_code == 202, resp.text

    assert queued == [sources[WORKSPACE_ID]]
    assert board == []
    with session_factory() as s:
        [delivery] = s.scalars(select(PMWebhookDelivery))
        assert delivery.status == PMDeliveryStatus.SKIPPED
