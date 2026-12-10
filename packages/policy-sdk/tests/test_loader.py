"""Tests for the ``.scf/policy.yaml`` loader (plan Task 1.10)."""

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
    policy = load_policy(repo_root / ".scf" / "policy.yaml")
    assert policy.repo_id == "github.com/org/api"


def test_load_policy_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_policy(tmp_path)


def test_load_policy_empty_file_raises(tmp_path: Path) -> None:
    scf_dir = tmp_path / ".scf"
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
    (repo / ".scf").mkdir(parents=True)
    (repo / ".scf" / "policy.yaml").symlink_to(target)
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
    (repo / ".scf").symlink_to(elsewhere, target_is_directory=True)

    with pytest.raises(PolicyFileRefused):
        load_policy(repo)


def test_a_direct_policy_path_that_is_a_link_is_refused(tmp_path: Path) -> None:
    (tmp_path / "real.yaml").write_text("repo_id: app\n", encoding="utf-8")
    (tmp_path / "link.yaml").symlink_to(tmp_path / "real.yaml")

    with pytest.raises(PolicyFileRefused):
        load_policy(tmp_path / "link.yaml")
    assert load_policy(tmp_path / "real.yaml").repo_id == "app"


def test_a_policy_that_is_a_fifo_is_refused(tmp_path: Path) -> None:
    (tmp_path / ".scf").mkdir()
    os.mkfifo(tmp_path / ".scf" / "policy.yaml")

    with pytest.raises(PolicyFileRefused):
        load_policy(tmp_path)


def test_a_policy_directory_that_is_a_file_means_no_policy(tmp_path: Path) -> None:
    (tmp_path / ".scf").write_text("", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        load_policy(tmp_path)


def _move_to_legacy_dir(repo: Path) -> None:
    (repo / ".scf").rename(repo / ".forge")


def test_a_policy_only_under_the_old_directory_is_read_with_a_warning(
    repo_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from scf_contracts import legacy_names

    legacy_names._warned.clear()
    _move_to_legacy_dir(repo_root)

    with caplog.at_level("WARNING"):
        assert load_policy(repo_root).repo_id == "github.com/org/api"
        load_policy(repo_root)

    warnings = [r.getMessage() for r in caplog.records if "deprecated" in r.getMessage()]
    assert warnings == [".forge/policy.yaml is deprecated, use .scf/policy.yaml (removed in 0.2.0)"]


def test_the_new_directory_wins_over_the_old_one(repo_root: Path) -> None:
    (repo_root / ".forge").mkdir()
    (repo_root / ".forge" / "policy.yaml").write_text("not: [valid", encoding="utf-8")

    assert load_policy(repo_root).repo_id == "github.com/org/api"


def test_an_old_directory_linked_outside_the_repo_is_not_read(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "policy.yaml").write_text("repo_id: app\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".forge").symlink_to(elsewhere, target_is_directory=True)

    with pytest.raises(FileNotFoundError):
        load_policy(repo)


def test_a_link_at_the_old_location_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside.yaml"
    outside.write_text("repo_id: x\n", encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".forge").mkdir(parents=True)
    (repo / ".forge" / "policy.yaml").symlink_to(outside)

    with pytest.raises(PolicyFileRefused):
        load_policy(repo)
