"""Tests for the ``.forge/policy.yaml`` loader (plan Task 1.10)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scf_contracts import Policy, PolicyEvaluator
from scf_policy import RepoPolicyEvaluator, load_policy
from scf_policy.loader import PolicyFileRefused


def test_load_policy_from_repo_root(repo_root: Path) -> None:
    policy = load_policy(repo_root)

    assert isinstance(policy, Policy)
    assert policy.repo_id == "github.com/org/api"
    assert policy.name == "Core API Service"
    assert "app/**" in policy.write_rules.allow
    assert "secrets/**" in policy.write_rules.deny
    assert policy.deploy_rules.allow_agent_deploy is False
    assert "production" in policy.deploy_rules.restricted_environments
    assert "deploy_prod" in policy.restricted_actions
    assert "read_repo" in policy.allowed_actions
    assert policy.commands["test"] == "pytest -q"


def test_load_policy_accepts_string_path(repo_root: Path) -> None:
    policy = load_policy(str(repo_root))
    assert policy.repo_id == "github.com/org/api"


def test_load_policy_accepts_direct_file_path(repo_root: Path) -> None:
    policy = load_policy(repo_root / ".forge" / "policy.yaml")
    assert policy.repo_id == "github.com/org/api"


def test_load_policy_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_policy(tmp_path)


def test_load_policy_empty_file_raises(tmp_path: Path) -> None:
    scf_dir = tmp_path / ".forge"
    scf_dir.mkdir()
    (scf_dir / "policy.yaml").write_text("", encoding="utf-8")
    with pytest.raises(ValueError):
        load_policy(tmp_path)


def test_evaluator_load_method(repo_root: Path) -> None:
    evaluator = RepoPolicyEvaluator()
    policy = evaluator.load(repo_root)
    assert policy.repo_id == "github.com/org/api"


def test_evaluator_conforms_to_protocol() -> None:
    assert isinstance(RepoPolicyEvaluator(), PolicyEvaluator)


# --------------------------------------------------------------------------- #
# The policy file is read only as a regular file inside the repository        #
# --------------------------------------------------------------------------- #

_OUTSIDE = "outside-marker-7f3a: not part of the repository\n"


def _repo_with_link(tmp_path: Path, target: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".forge").mkdir(parents=True)
    (repo / ".forge" / "policy.yaml").symlink_to(target)
    return repo


def test_a_policy_linked_outside_the_repo_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside.yaml"
    outside.write_text(_OUTSIDE, encoding="utf-8")
    repo = _repo_with_link(tmp_path, outside)

    with pytest.raises(PolicyFileRefused) as info:
        load_policy(repo)
    assert "outside-marker" not in str(info.value)


def test_a_policy_linked_to_a_file_inside_the_repo_is_refused(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "real.yaml").write_text("repo_id: app\n", encoding="utf-8")
    _repo_with_link(tmp_path, repo / "real.yaml")

    with pytest.raises(PolicyFileRefused):
        load_policy(repo)


def test_a_policy_directory_linked_outside_the_repo_is_refused(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "policy.yaml").write_text("repo_id: app\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".forge").symlink_to(elsewhere, target_is_directory=True)

    with pytest.raises(PolicyFileRefused):
        load_policy(repo)


def test_a_direct_policy_path_that_is_a_link_is_refused(tmp_path: Path) -> None:
    (tmp_path / "real.yaml").write_text("repo_id: app\n", encoding="utf-8")
    (tmp_path / "link.yaml").symlink_to(tmp_path / "real.yaml")

    with pytest.raises(PolicyFileRefused):
        load_policy(tmp_path / "link.yaml")
    assert load_policy(tmp_path / "real.yaml").repo_id == "app"


def test_a_policy_that_is_a_fifo_is_refused(tmp_path: Path) -> None:
    (tmp_path / ".forge").mkdir()
    os.mkfifo(tmp_path / ".forge" / "policy.yaml")

    with pytest.raises(PolicyFileRefused):
        load_policy(tmp_path)


def test_a_policy_directory_that_is_a_file_means_no_policy(tmp_path: Path) -> None:
    (tmp_path / ".forge").write_text("", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        load_policy(tmp_path)
