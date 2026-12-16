"""F22 contract-widening tests: multi-repo DTOs + V1 back-compat properties."""

from __future__ import annotations

import subprocess
import uuid

import pytest
from pydantic import ValidationError

import scf_contracts as fc


def test_repo_target_v1_defaults_are_backcompat() -> None:
    """A V1-shaped RepoTarget parses with the new fields defaulted."""
    rt = fc.RepoTarget(repo="github.com/org/api", base_branch="main")
    assert rt.role == "secondary"
    assert rt.depends_on == []
    assert rt.skill_profile is None
    assert rt.required_for_merge is True


def test_repo_target_multi_repo_fields() -> None:
    rt = fc.RepoTarget(
        repo="github.com/org/web",
        role="primary",
        depends_on=["github.com/org/api"],
        skill_profile="frontend-ui",
        required_for_merge=False,
    )
    assert rt.role == "primary"
    assert rt.depends_on == ["github.com/org/api"]
    assert rt.skill_profile == "frontend-ui"
    assert rt.required_for_merge is False


def test_objective_primary_repo_target_prefers_role() -> None:
    obj = fc.AgentObjective(
        objective="x",
        repo_targets=[
            fc.RepoTarget(repo="a", role="secondary"),
            fc.RepoTarget(repo="b", role="primary"),
        ],
    )
    assert obj.primary_repo_target is not None
    assert obj.primary_repo_target.repo == "b"
    # V1 back-compat alias.
    assert obj.repo_target is not None
    assert obj.repo_target.repo == "b"


def test_objective_single_repo_target_is_primary_even_if_secondary() -> None:
    """V1 single-repo: the lone target is the primary regardless of role."""
    obj = fc.AgentObjective(
        objective="x",
        repo_targets=[fc.RepoTarget(repo="only", role="secondary")],
    )
    assert obj.primary_repo_target is not None
    assert obj.primary_repo_target.repo == "only"


def test_objective_no_repo_targets() -> None:
    obj = fc.AgentObjective(objective="x")
    assert obj.primary_repo_target is None
    assert obj.repo_target is None


def test_agent_run_result_changed_files_backcompat() -> None:
    result = fc.AgentRunResult(
        repo_change_sets=[
            fc.RepoChangeSet(repo="a", changed_files=["x.py"], has_changes=True),
            fc.RepoChangeSet(repo="b", changed_files=["y.py"], has_changes=True),
        ]
    )
    # V1 callers read .changed_files -> primary (first) repo only.
    assert result.changed_files == ["x.py"]


def test_agent_run_result_changed_files_empty_when_no_change_sets() -> None:
    assert fc.AgentRunResult().changed_files == []


def test_merge_plan_dto() -> None:
    plan = fc.MergePlan(
        primary_repo_id="a",
        merge_order=["a", "b"],
        edges={"a": [], "b": ["a"]},
    )
    assert plan.merge_order == ["a", "b"]


def test_pr_group_and_links() -> None:
    group = fc.PRGroup(
        id=uuid.uuid4(),
        merge_order=["a", "b"],
        prs=[
            fc.CrossPRLink(repo_id="a", pr_number=1, merge_order=0),
            fc.CrossPRLink(repo_id="b", pr_number=2, merge_order=1),
        ],
        status="open",
    )
    assert group.status == "open"
    assert [p.pr_number for p in group.prs] == [1, 2]


def test_merge_gate_result_and_outcome() -> None:
    gate = fc.MultiRepoMergeGateResult(
        can_merge=False,
        repos=[fc.RepoMergeStatus(repo_id="a", blocking_reasons=["a: not approved"])],
        merge_order=["a"],
        blocking_reasons=["a: not approved"],
    )
    outcome = fc.MergeGroupOutcome(status="blocked", gate=gate)
    assert outcome.status == "blocked"
    assert outcome.gate is not None and outcome.gate.can_merge is False


def test_unknown_repo_error_carries_repo() -> None:
    err = fc.UnknownRepoError("github.com/org/x")
    assert err.repo == "github.com/org/x"
    assert isinstance(err, fc.ScfError)
    assert isinstance(err, KeyError)


@pytest.mark.parametrize(("given", "kept"), [("scf/", "scf"), ("scf", "scf"), ("a/b//", "a/b")])
def test_branch_prefix_drops_its_trailing_slash(given: str, kept: str) -> None:
    """#597: ``scf/`` joined to ``/run-<id>`` must not make ``scf//run-<id>``."""
    assert fc.RepoTarget(repo="r", branch_prefix=given).branch_prefix == kept


@pytest.mark.parametrize(
    "prefix",
    ["scf", "scf/", "team/scf", "a..b", "-x", "/scf", "a//b", ".hidden", "a/.b", "x.lock",
     "a.lock/b", "a b", "a~b", "a^b", "a:b", "a?b", "a*b", "a[b", "a\\b", "a@{b", "a@b", "a\tb"],
)  # fmt: skip
def test_branch_prefix_is_refused_exactly_when_git_refuses_the_branch(prefix: str) -> None:
    """#597: the prefix is checked as git checks ``<prefix>/x``, when the run is made."""
    git = subprocess.run(  # nosec B603 B607  # fixed argv, no shell
        ["git", "check-ref-format", "--branch", f"{prefix.rstrip('/')}/x"], capture_output=True
    )
    if git.returncode == 0:
        assert fc.RepoTarget(repo="r", branch_prefix=prefix).branch_prefix
    else:
        with pytest.raises(ValidationError, match="branch_prefix"):
            fc.RepoTarget(repo="r", branch_prefix=prefix)


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        ({"repo_targets": []}, "exactly one repository"),
        ({"repo_targets": [{"repo": "a/b"}, {"repo": "a/c"}]}, "exactly one repository"),
        ({"execution_mode": "supervised_multi_agent"}, "single_agent"),
        ({"task_id": str(uuid.uuid4())}, "task_id"),
        ({"acceptance_criteria": [{"id": "AC1", "text": "t"}]}, "acceptance_criteria"),
    ],
)
def test_a_report_run_takes_one_repository_and_nothing_to_change(
    extra: dict[str, object], reason: str
) -> None:
    """#649: a setting that only makes sense for a change is refused, never ignored."""
    report = {"objective": "x", "run_kind": "report", "repo_targets": [{"repo": "a/b"}]}
    assert fc.AgentObjective.model_validate(report).run_kind == "report"
    with pytest.raises(ValidationError, match=reason):
        fc.AgentObjective.model_validate({**report, **extra})
    assert fc.AgentObjective.model_validate({"objective": "x", **extra}).run_kind == "change"


def test_a_report_run_reads_a_local_checkout_in_place_of_a_repository() -> None:
    """#649: one source to read, a repository or a checkout, and only for a report."""
    local = {"objective": "x", "run_kind": "report", "local_root": "sample"}
    assert fc.AgentObjective.model_validate(local).repo_targets == []
    with pytest.raises(ValidationError, match="exactly one repository"):
        fc.AgentObjective.model_validate({**local, "repo_targets": [{"repo": "a/b"}]})
    with pytest.raises(ValidationError, match="only a report run"):
        fc.AgentObjective.model_validate({**local, "run_kind": "change"})
    with pytest.raises(ValidationError, match="local_root"):
        fc.AgentObjective.model_validate({**local, "local_root": ""})
