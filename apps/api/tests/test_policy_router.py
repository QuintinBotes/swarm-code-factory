"""Integration tests for the policy router (Phase 2 Task 2.1 wires ``/policy/*``).

Exercises the real handlers wired to a :class:`~scf_policy.RepoPolicyEvaluator`:
loading ``.forge/policy.yaml`` from a repo root and evaluating a tool call against
an inline or loaded policy. Errors map: missing policy -> 404; no policy/repo, a
repo root that is not a directory or an invalid policy -> 422; a repo root outside
the workspace's directory or a linked policy file -> 403. Error details carry no
file content and no server path.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from scf_api.main import create_app
from scf_api.settings import get_settings

WORKSPACE_ID = "00000000-0000-0000-0000-0000000000a1"


@pytest.fixture
def client(authenticate_app: Callable[..., FastAPI]) -> Iterator[TestClient]:
    app = create_app()
    authenticate_app(app)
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
        "name: Demo\n"
        "write_rules:\n"
        "  allow: ['app/**']\n"
        "  deny: ['secrets/**']\n"
        "allowed_actions: ['read_file']\n",
        encoding="utf-8",
    )


def test_load_policy_from_repo_root(client: TestClient, repo: Path) -> None:
    _write_policy(repo)
    for repo_root in (str(repo), "repo"):
        resp = client.get("/policy", params={"repo_root": repo_root})
        assert resp.status_code == 200, (repo_root, resp.text)
        body = resp.json()
        assert body["repo_id"] == "demo"
        assert body["write_rules"]["allow"] == ["app/**"]


def test_a_file_named_as_repo_root_is_refused(client: TestClient, repo: Path) -> None:
    _write_policy(repo)
    (repo / "notes.yaml").write_text("repo_id: notes\nname: Notes\n", encoding="utf-8")
    for repo_root in ("repo/.forge/policy.yaml", "repo/notes.yaml"):
        resp = client.get("/policy", params={"repo_root": repo_root})
        assert resp.status_code == 422, (repo_root, resp.text)
        assert resp.json() == {"detail": "repo_root must name a repository directory"}


def test_load_policy_missing_is_404(client: TestClient, repo: Path) -> None:
    resp = client.get("/policy", params={"repo_root": str(repo)})
    assert resp.status_code == 404
    assert resp.json() == {"detail": "the repository has no policy file"}
    assert str(repo.parent) not in resp.text


def test_a_linked_policy_file_is_refused(client: TestClient, repo: Path) -> None:
    _write_policy(repo / "elsewhere")
    (repo / ".forge").mkdir()
    (repo / ".forge" / "policy.yaml").symlink_to(repo / "elsewhere" / ".forge" / "policy.yaml")
    resp = client.get("/policy", params={"repo_root": "repo"})
    assert resp.status_code == 403, resp.text
    assert resp.json() == {"detail": "policy file is not a regular file in the repository"}


def test_an_invalid_policy_names_fields_but_not_content(client: TestClient, repo: Path) -> None:
    (repo / ".forge").mkdir()
    (repo / ".forge" / "policy.yaml").write_text(
        "database:\n  password: fake-pass-0000\n", encoding="utf-8"
    )
    action = {"tool": "write_file", "action": "write_file", "path": "app/x"}
    for resp in (
        client.get("/policy", params={"repo_root": "repo"}),
        client.post("/policy/evaluate", json={"action": action, "repo_root": "repo"}),
    ):
        assert resp.status_code == 422, resp.text
        assert "fake-pass-0000" not in resp.text
        assert "password" not in resp.text
        assert "input" not in resp.text
        assert str(repo) not in resp.text
        assert all(set(e) == {"loc", "type"} for e in resp.json()["detail"])


def test_a_policy_that_is_not_yaml_is_422_without_content(client: TestClient, repo: Path) -> None:
    (repo / ".forge").mkdir()
    (repo / ".forge" / "policy.yaml").write_text("key: [fake-pass-0000\n", encoding="utf-8")
    resp = client.get("/policy", params={"repo_root": "repo"})
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"detail": "policy file is not a valid YAML mapping"}


def test_a_repo_root_is_refused_when_no_directory_is_configured(
    client: TestClient, tmp_path: Path
) -> None:
    _write_policy(tmp_path)
    resp = client.get("/policy", params={"repo_root": str(tmp_path)})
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
    action = {"tool": "write_file", "action": "write_file", "path": "app/x"}
    for repo_root in (
        str(tmp_path / "outside"),
        str(tmp_path / "outside" / ".forge" / "policy.yaml"),
        "..",
        f"../{other.name}",
        str(other),
        "escape",
        "linked",
    ):
        resp = client.get("/policy", params={"repo_root": repo_root})
        assert resp.status_code == 403, (repo_root, resp.text)
        for op in ("evaluate", "simulate", "test"):
            resp = client.post(f"/policy/{op}", json={"action": action, "repo_root": repo_root})
            assert resp.status_code == 403, (op, repo_root, resp.text)


def test_a_suite_linked_out_of_the_workspace_directory_is_refused(
    client: TestClient, repo: Path, tmp_path: Path
) -> None:
    _write_policy(repo)
    (tmp_path / "suite.yaml").write_text("cases: []\n", encoding="utf-8")
    (repo / ".forge" / "policy.tests.yaml").symlink_to(tmp_path / "suite.yaml")
    resp = client.post("/policy/test", json={"repo_root": "repo"})
    assert resp.status_code == 403, resp.text


def test_suite_errors_carry_no_path_or_content(client: TestClient, repo: Path) -> None:
    _write_policy(repo)
    resp = client.post("/policy/test", json={"repo_root": "repo"})
    assert resp.status_code == 404, resp.text
    assert resp.json() == {"detail": "the repository has no policy test suite"}
    (repo / ".forge" / "policy.tests.yaml").write_text(
        "cases:\n  password: fake-pass-0000\n", encoding="utf-8"
    )
    resp = client.post("/policy/test", json={"repo_root": "repo"})
    assert resp.status_code == 422, resp.text
    assert "fake-pass-0000" not in resp.text
    assert "password" not in resp.text
    assert str(repo) not in resp.text


def test_evaluate_with_inline_policy_allows_app_write(client: TestClient) -> None:
    payload = {
        "action": {"tool": "write_file", "action": "write_file", "path": "app/main.py"},
        "policy": {
            "repo_id": "demo",
            "write_rules": {"allow": ["app/**"], "deny": ["secrets/**"]},
        },
    }
    resp = client.post("/policy/evaluate", json=payload)
    assert resp.status_code == 200, resp.text
    assert resp.json()["effect"] == "allow"


def test_evaluate_denies_secrets_write(client: TestClient) -> None:
    payload = {
        "action": {"tool": "write_file", "action": "write_file", "path": "secrets/x"},
        "policy": {
            "repo_id": "demo",
            "write_rules": {"allow": ["app/**"], "deny": ["secrets/**"]},
        },
    }
    resp = client.post("/policy/evaluate", json=payload)
    assert resp.status_code == 200, resp.text
    assert resp.json()["effect"] == "deny"


def test_evaluate_loads_policy_from_repo_root(client: TestClient, repo: Path) -> None:
    _write_policy(repo)
    payload = {
        "action": {"tool": "write_file", "action": "write_file", "path": "secrets/x"},
        "repo_root": "repo",
    }
    resp = client.post("/policy/evaluate", json=payload)
    assert resp.status_code == 200, resp.text
    assert resp.json()["effect"] == "deny"


def test_evaluate_without_policy_or_repo_is_422(client: TestClient) -> None:
    payload = {"action": {"tool": "write_file", "action": "write_file", "path": "app/x"}}
    resp = client.post("/policy/evaluate", json=payload)
    assert resp.status_code == 422
