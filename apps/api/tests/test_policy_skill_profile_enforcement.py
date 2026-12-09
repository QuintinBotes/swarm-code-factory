"""F40-POL-GOVERNANCE — ``skill_profiles.allowed`` enforced at run creation (422)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from scf_api.db import get_db
from scf_api.main import create_app
from scf_api.routers.agent import _scripted_fallback_runner, get_agent_enqueue, get_agent_runner
from scf_api.settings import get_settings

WORKSPACE_ID = "00000000-0000-0000-0000-0000000000a1"


@pytest.fixture
def client(
    authenticate_app: Callable[..., FastAPI],
    agent_session: Session,
) -> Iterator[TestClient]:
    app = create_app()
    authenticate_app(app)
    app.dependency_overrides[get_db] = lambda: agent_session
    app.dependency_overrides[get_agent_runner] = _scripted_fallback_runner
    app.dependency_overrides[get_agent_enqueue] = lambda: lambda objective: None
    with TestClient(app) as c:
        yield c


@pytest.fixture
def repo(client: TestClient, tmp_path: Path) -> Path:
    """A repo inside the workspace's directory, under a configured sync root."""
    settings = get_settings().model_copy(update={"knowledge_sync_root": str(tmp_path / "sync")})
    client.app.dependency_overrides[get_settings] = lambda: settings
    repo = tmp_path / "sync" / WORKSPACE_ID / "repo"
    repo.mkdir(parents=True)
    return repo


def _write_policy(root: Path) -> None:
    (root / ".forge").mkdir(parents=True, exist_ok=True)
    (root / ".forge" / "policy.yaml").write_text(
        "repo_id: demo\n"
        "skill_profiles:\n"
        "  default: backend-tdd\n"
        "  allowed: [backend-tdd, security-review]\n",
        encoding="utf-8",
    )


def _objective(root: Path | str, profile: str | None) -> dict:
    obj: dict = {"objective": "do work", "context": {"repo_root": str(root)}}
    if profile is not None:
        obj["skill_profile"] = {"name": profile}
    return obj


def test_disallowed_profile_is_rejected_422(client: TestClient, repo: Path) -> None:
    _write_policy(repo)
    resp = client.post("/agent/runs", json=_objective(repo, "yolo-ship-it"))
    assert resp.status_code == 422, resp.text
    assert "yolo-ship-it" in resp.text


def test_allowed_profile_is_admitted(client: TestClient, repo: Path) -> None:
    _write_policy(repo)
    resp = client.post("/agent/runs", json=_objective("repo", "security-review"))
    assert resp.status_code == 202, resp.text


def test_no_repo_root_skips_enforcement(client: TestClient) -> None:
    resp = client.post("/agent/runs", json={"objective": "no policy context"})
    assert resp.status_code == 202, resp.text


def test_default_profile_admitted_when_unspecified(client: TestClient, repo: Path) -> None:
    _write_policy(repo)
    resp = client.post("/agent/runs", json=_objective(repo, None))
    assert resp.status_code == 202, resp.text


def test_a_repo_root_is_refused_when_no_directory_is_configured(
    client: TestClient, tmp_path: Path
) -> None:
    _write_policy(tmp_path)
    resp = client.post("/agent/runs", json=_objective(tmp_path, "security-review"))
    assert resp.status_code == 403, resp.text


def test_a_repo_root_outside_the_workspace_directory_is_refused(
    client: TestClient, repo: Path, tmp_path: Path
) -> None:
    workspace = repo.parent
    other = workspace.parent / "00000000-0000-0000-0000-0000000000b2"
    _write_policy(other)
    _write_policy(tmp_path / "outside")
    (workspace / "escape").symlink_to(other, target_is_directory=True)
    (workspace / "linked" / ".forge").mkdir(parents=True)
    (workspace / "linked" / ".forge" / "policy.yaml").symlink_to(
        tmp_path / "outside" / ".forge" / "policy.yaml"
    )
    for repo_root in (
        str(tmp_path / "outside"),
        "..",
        f"../{other.name}",
        str(other),
        "escape",
        "linked",
    ):
        resp = client.post("/agent/runs", json=_objective(repo_root, "security-review"))
        assert resp.status_code == 403, (repo_root, resp.text)


def test_a_policy_file_named_as_repo_root_is_refused(client: TestClient, repo: Path) -> None:
    _write_policy(repo)
    resp = client.post("/agent/runs", json=_objective("repo/.forge/policy.yaml", "security-review"))
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": "repo_root must name a repository directory"}


def test_a_repo_root_not_checked_out_yet_applies_no_restriction(
    client: TestClient, repo: Path
) -> None:
    resp = client.post("/agent/runs", json=_objective("not-synced-yet", "security-review"))
    assert resp.status_code == 202, resp.text
