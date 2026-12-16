"""Pipeline CRUD + policy binding (AC1, AC2, AC3)."""

from __future__ import annotations

import uuid
from collections.abc import Callable

from conftest import APPROVER_ID, OTHER_WS_ID, configure_pipeline, pipeline_body
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts import UserRole
from scf_db.models import User


def test_upsert_persists_ordered_and_restricted(
    client_factory: Callable[..., TestClient], project_id: uuid.UUID
) -> None:
    admin = client_factory(UserRole.ADMIN)
    resp = configure_pipeline(admin, project_id)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    envs = {e["name"]: e for e in data["environments"]}
    assert [e["name"] for e in data["environments"]] == ["dev", "staging", "production"]
    assert envs["dev"]["is_restricted"] is False
    assert envs["staging"]["is_restricted"] is True
    assert envs["production"]["is_restricted"] is True
    assert envs["production"]["requires_approval"] is True


def test_restricted_unset_rejected_422(
    client_factory: Callable[..., TestClient], project_id: uuid.UUID
) -> None:
    admin = client_factory(UserRole.ADMIN)
    body = pipeline_body()
    body["environments"][2]["is_restricted"] = False  # production is policy-restricted
    resp = admin.put(f"/projects/{project_id}/pipeline", json=body)
    assert resp.status_code == 422


def test_pipeline_refuses_security_clean_without_a_source(
    client_factory: Callable[..., TestClient], project_id: uuid.UUID
) -> None:
    admin = client_factory(UserRole.ADMIN)
    body = pipeline_body()
    body["environments"][1]["gate_config"]["required_checks"].append("security_clean")
    path = f"/projects/{project_id}/pipeline"

    resp = admin.put(path, json=body)

    assert resp.status_code == 422
    assert "security_clean has no source yet" in resp.json()["detail"]
    assert admin.get(path).status_code == 404


def test_unknown_env_rejected_422(
    client_factory: Callable[..., TestClient], project_id: uuid.UUID
) -> None:
    admin = client_factory(UserRole.ADMIN)
    body = pipeline_body()
    body["environments"].append(
        {
            "name": "qa",
            "rank": 3,
            "provider_config": {"provider": "null"},
            "health_check": {"kind": "none"},
        }
    )
    resp = admin.put(f"/projects/{project_id}/pipeline", json=body)
    assert resp.status_code == 422


def test_optimistic_version_conflict_409(
    client_factory: Callable[..., TestClient], project_id: uuid.UUID
) -> None:
    admin = client_factory(UserRole.ADMIN)
    assert configure_pipeline(admin, project_id, version=1).status_code == 200
    # First edit at version 1 -> 200 (bumps to 2). Second stale edit at 1 -> 409.
    assert configure_pipeline(admin, project_id, version=1).status_code == 200
    assert configure_pipeline(admin, project_id, version=1).status_code == 409


def test_get_pipeline_roundtrip(
    client_factory: Callable[..., TestClient], project_id: uuid.UUID
) -> None:
    admin = client_factory(UserRole.ADMIN)
    configure_pipeline(admin, project_id)
    resp = admin.get(f"/projects/{project_id}/pipeline")
    assert resp.status_code == 200
    assert resp.json()["repo_id"] == "github.com/org/api"


def test_only_admins_read_health_check_urls_and_commands(
    client_factory: Callable[..., TestClient], project_id: uuid.UUID
) -> None:
    admin = client_factory(UserRole.ADMIN)
    path = f"/projects/{project_id}/pipeline"
    body = pipeline_body()
    body["environments"][1]["health_check"] = {"kind": "command", "command": "check-staging"}
    assert admin.put(path, json=body).status_code == 200

    reader = client_factory(UserRole.VIEWER).get(path)
    assert reader.status_code == 200
    for env in reader.json()["environments"]:
        assert "url" not in env["health_check"]
        assert "command" not in env["health_check"]

    envs = admin.get(path).json()["environments"]
    assert envs[0]["health_check"]["url"] == "http://dev.test/health"
    assert envs[1]["health_check"]["command"] == "check-staging"


def test_upsert_refuses_another_workspaces_approver_as_none(
    client_factory: Callable[..., TestClient],
    project_id: uuid.UUID,
    session_factory: sessionmaker[Session],
) -> None:
    """An approver of another workspace answers as one that names nothing (#342)."""
    other = uuid.uuid4()
    with session_factory() as s:
        s.add(
            User(id=other, workspace_id=OTHER_WS_ID, email="o@other.test", name="O", role="member")
        )
        s.commit()
    admin = client_factory(UserRole.ADMIN)

    def upsert(field: str, ident: uuid.UUID) -> tuple[int, str]:
        body = pipeline_body()
        body["environments"][1]["gate_config"][field] = [str(ident)]
        resp = admin.put(f"/projects/{project_id}/pipeline", json=body)
        return resp.status_code, resp.text.replace(str(ident), "<id>")

    for field in ("approver_user_ids", "approver_team_ids"):
        assert upsert(field, other) == upsert(field, uuid.uuid4())
        assert upsert(field, other)[0] == 404
    assert upsert("approver_user_ids", APPROVER_ID)[0] == 200
