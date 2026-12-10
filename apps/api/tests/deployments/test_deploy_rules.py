"""What a pipeline's settings ask for is what a deployment gets."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from conftest import APPROVER_ID, MEMBER_ID, WS_ID, configure_pipeline, pipeline_body
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from scf_api.deps import Principal, get_current_principal
from scf_api.settings import get_settings
from scf_contracts import UserRole
from scf_db.models import RepositoryConnection, Team, TeamMember

Clients = Callable[..., TestClient]


@pytest.fixture
def outside_development(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("SCF_ENVIRONMENT", "staging")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _put(admin: TestClient, project_id: uuid.UUID, body: dict[str, Any]) -> Any:
    return admin.put(f"/projects/{project_id}/pipeline", json=body)


def _deploy(client: TestClient, project_id: uuid.UUID, commit: str, **body: Any) -> Any:
    made = client.post(
        f"/projects/{project_id}/deployments",
        json={"environment": "dev", "commit_sha": commit, **body},
    )
    assert made.status_code == 201, made.text
    return made.json()


# ----------------------------------------------------------------- approver teams
@pytest.mark.parametrize("joined", [None, "approvers", "nested"])
def test_a_named_team_approves_and_others_do_not(
    joined: str | None,
    client_factory: Clients,
    project_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as s:
        team = Team(workspace_id=WS_ID, name="Approvers", key="approvers")
        s.add(team)
        s.flush()
        nested = Team(workspace_id=WS_ID, name="Nested", key="nested", parent_team_id=team.id)
        s.add(nested)
        s.flush()
        if joined:
            member_of = {"approvers": team.id, "nested": nested.id}[joined]
            s.add(TeamMember(workspace_id=WS_ID, team_id=member_of, user_id=APPROVER_ID))
        s.commit()
        team_id = str(team.id)
    body = pipeline_body()
    body["environments"][0]["requires_approval"] = True
    body["environments"][0]["gate_config"]["approver_team_ids"] = [team_id]
    assert _put(client_factory(UserRole.ADMIN), project_id, body).status_code == 200
    made = _deploy(client_factory(), project_id, "abc123")

    approver = client_factory(user_id=APPROVER_ID)
    answer = approver.post(f"/deployments/{made['id']}/decision", json={"decision": "approve"})

    assert answer.status_code == (200 if joined else 403), answer.text


# ---------------------------------------------------------------------- rollbacks
@pytest.mark.parametrize("needs_approval", [False, True])
@pytest.mark.parametrize("enabled", [True, False])
def test_a_rollback_waits_for_a_person_only_where_the_environment_says_so(
    needs_approval: bool, enabled: bool, client_factory: Clients, project_id: uuid.UUID
) -> None:
    admin, member = client_factory(UserRole.ADMIN), client_factory(user_id=MEMBER_ID)
    body = pipeline_body()
    body["environments"][0]["gate_config"]["rollback_requires_approval"] = needs_approval
    assert _put(admin, project_id, body).status_code == 200
    _deploy(member, project_id, "old111")
    live = _deploy(member, project_id, "new222")
    assert _put(admin, project_id, {**body, "enabled": enabled}).status_code == 200

    made = member.post(f"/deployments/{live['id']}/rollback").json()

    assert (made["kind"], made["commit_sha"]) == ("rollback", "old111")
    assert made["state"] == ("awaiting_approval" if needs_approval else "succeeded")
    if needs_approval:
        decision = f"/deployments/{made['id']}/decision"
        assert member.post(decision, json={"decision": "approve"}).status_code == 403
        approved = client_factory(user_id=APPROVER_ID).post(decision, json={"decision": "approve"})
        assert approved.json()["state"] == "succeeded"


# ------------------------------------------------------------- a disabled pipeline
def test_a_disabled_pipeline_deploys_nothing(
    client_factory: Clients, project_id: uuid.UUID
) -> None:
    admin = client_factory(UserRole.ADMIN)
    assert _put(admin, project_id, {**pipeline_body(), "enabled": False}).status_code == 200

    made = _deploy(client_factory(), project_id, "abc123")

    assert (made["state"], made["failure_reason"]) == ("gate_rejected", "the pipeline is disabled")


# --------------------------------------------------------------- who asked for it
@pytest.mark.parametrize("asked", ["manual", "auto_promote", "rollback", "agent"])
@pytest.mark.parametrize(
    ("caller", "trigger"),
    [
        ({"auth_method": "session_jwt", "decides": True}, "manual"),
        ({"auth_method": "api_key", "decides": True}, "manual"),
        ({"auth_method": "api_key"}, "automation"),
        ({"auth_method": "api_key", "agent": True}, "agent"),
    ],
)
def test_a_deployments_trigger_is_its_caller(
    asked: str,
    caller: dict[str, Any],
    trigger: str,
    client_factory: Clients,
    project_id: uuid.UUID,
) -> None:
    configure_pipeline(client_factory(UserRole.ADMIN), project_id)
    client = client_factory()
    client.app.dependency_overrides[get_current_principal] = lambda: Principal(
        user_id=MEMBER_ID, workspace_id=WS_ID, role=UserRole.MEMBER, **caller
    )

    made = _deploy(client, project_id, "abc123", trigger=asked)

    trigger = "agent" if asked == "agent" else trigger
    assert made["trigger"] == trigger
    # The policy does not let an agent deploy on its own.
    assert made["state"] == ("awaiting_approval" if trigger == "agent" else "succeeded")


# ---------------------------------------------------------- connected repositories
@pytest.mark.usefixtures("outside_development")
def test_a_pipeline_takes_only_a_repository_the_workspace_has_connected(
    client_factory: Clients, project_id: uuid.UUID, session_factory: sessionmaker[Session]
) -> None:
    admin = client_factory(UserRole.ADMIN)
    refused = configure_pipeline(admin, project_id)
    assert refused.status_code == 422
    assert "not connected" in refused.text

    with session_factory() as s:
        connection = RepositoryConnection(workspace_id=WS_ID, repo_id="1", name="org/api")
        s.add(connection)
        s.commit()
        assert configure_pipeline(admin, project_id).status_code == 200
        # A pipeline that has it keeps it, so that it can still be disabled.
        connection.is_active = False
        s.commit()
    assert _put(admin, project_id, {**pipeline_body(), "enabled": False}).status_code == 200


# ------------------------------------------------------------- what a reader sees
def test_only_an_admin_sees_how_an_environment_deploys(
    client_factory: Clients, project_id: uuid.UUID
) -> None:
    admin = client_factory(UserRole.ADMIN)
    config = {"provider": "webhook", "url": "https://deploy.test/x", "inputs": {"a": "b"}}
    body = pipeline_body()
    body["environments"][0]["provider_config"] = config
    assert _put(admin, project_id, body).status_code == 200

    def shown(role: UserRole) -> Any:
        read = client_factory(role).get(f"/projects/{project_id}/pipeline")
        return read.json()["environments"][0]["provider_config"]

    assert shown(UserRole.ADMIN) == config
    assert shown(UserRole.MEMBER) == shown(UserRole.VIEWER) == {"provider": "webhook"}


def test_a_refused_pipeline_is_not_repeated(client_factory: Clients, project_id: uuid.UUID) -> None:
    body = pipeline_body()
    body["environments"][0]["provider_config"] = {"headers": {"Authorization": "Bearer a-value"}}

    refused = _put(client_factory(UserRole.ADMIN), project_id, body)

    assert refused.status_code == 422
    assert "secret_name" in refused.text
    assert "a-value" not in refused.text
