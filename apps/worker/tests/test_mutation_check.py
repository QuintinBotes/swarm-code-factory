"""Mutation testing on the changed lines goes to the reviewer and blocks nothing (#401)."""

from __future__ import annotations

import json
import shlex
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import test_temporal_run_checks as base
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts import Policy
from scf_worker import mutation_check

factory = base.factory
repo = base.repo
reviewer = base.reviewer

REPORT = Path(__file__).parent / "fixtures" / "mutation_report.json"
REPORT_PATH = "out/mutation.json"
#: Exits 1 like an engine under its own ``break`` threshold.
WRITES = f"mkdir -p out && cat {shlex.quote(str(REPORT))} > {REPORT_PATH}; exit 1"


def _policy(command: str = WRITES, **block: Any) -> Policy:
    mutation = {"command": command, "report_path": REPORT_PATH, "timeout_seconds": 60, **block}
    return Policy.model_validate({"repo_id": "app", "mutation": mutation})


@pytest.fixture
def facts(repo: tuple[Path, Path]) -> Callable[[Policy], dict[str, Any]]:
    _, mirror = repo

    def run(policy: Policy) -> dict[str, Any]:
        return mutation_check.mutation_facts(
            mirror,
            base="main",
            head=base.BRANCH,
            policy=policy,
            run_id=uuid.uuid4(),
            workspace_id=base.WS,
        )

    return run


@pytest.mark.parametrize("path", ["/etc/report.json", "../report.json", "a/../../b", ".git/x", "."])
def test_the_report_path_stays_in_the_repository(path: str) -> None:
    with pytest.raises(ValueError, match="report_path"):
        _policy(report_path=path)


def test_only_mutants_on_lines_the_change_adds_count(
    facts: Callable[[Policy], dict[str, Any]], repo: tuple[Path, Path]
) -> None:
    """The report's survivors on line 7 and in README.md are not on added lines."""
    assert facts(_policy()) == {
        "status": "ran",
        "killed": 1,
        "survived": 1,
        "no_coverage": 1,
        "timed_out": 0,
        "survivors": [
            {
                "file": "MARKER",
                "line": 1,
                "mutator": "BooleanLiteral",
                "replacement": "false",
                "covered": True,
            },
            {
                "file": "MARKER",
                "line": 1,
                "mutator": "StringLiteral",
                "replacement": '""',
                "covered": False,
            },
        ],
    }
    assert base._worktrees(repo[1]) == 1, "its worktree is removed"


def test_absolute_paths_are_read_from_the_reports_project_root(
    facts: Callable[[Policy], dict[str, Any]], tmp_path: Path
) -> None:
    report = json.loads(REPORT.read_text())
    report["projectRoot"] = "/build"
    report["files"] = {f"/build/{name}": file for name, file in report["files"].items()}
    absolute = tmp_path / "absolute.json"
    absolute.write_text(json.dumps(report))

    result = facts(_policy(f"mkdir -p out && cp {shlex.quote(str(absolute))} {REPORT_PATH}"))

    assert (result["status"], result["survived"]) == ("ran", 1)


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        ("exit 3", "report_missing: the command exited 3"),
        ("mkdir -p out && echo '{' > out/mutation.json", "report_malformed"),
        ("mkdir -p out && echo '{\"files\": {}}' > out/mutation.json", "report_malformed"),
        ("mkdir -p out && ln -s /etc/hosts out/mutation.json", "report_outside_repository"),
        ("mkdir -p out/mutation.json", "report_missing: the command exited 0"),
        (
            f"mkdir -p out && sed 's/Killed/Pending/' {shlex.quote(str(REPORT))} > {REPORT_PATH}",
            "report_incomplete: a mutant on a changed line is pending",
        ),
        (
            f'mkdir -p out && sed -e \'s/"MARKER"/"x"/\' -e \'s/"README.md"/"y"/\' '
            f"{shlex.quote(str(REPORT))} > {REPORT_PATH}",
            "report_paths_unknown: none is a path from the repository root",
        ),
    ],
)
def test_a_report_that_cannot_be_used_is_not_run_never_a_pass(
    facts: Callable[[Policy], dict[str, Any]], command: str, reason: str
) -> None:
    assert facts(_policy(command)) == {"status": "not_run", "reason": reason}


def test_a_report_that_is_late_or_too_large_is_not_run(
    facts: Callable[[Policy], dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    late = facts(_policy(f"{WRITES.removesuffix('; exit 1')}; sleep 30", timeout_seconds=1))
    assert late == {"status": "not_run", "reason": "timed_out"}
    monkeypatch.setattr(mutation_check, "MAX_REPORT_BYTES", 10)
    assert facts(_policy()) == {"status": "not_run", "reason": "report_too_large"}
    soon = datetime.now(UTC) + timedelta(seconds=1)
    monkeypatch.setattr(mutation_check, "activity_deadline", lambda: soon)
    assert facts(_policy()) == {"status": "not_run", "reason": "no_time_left"}


def test_a_report_the_change_committed_is_not_read(
    facts: Callable[[Policy], dict[str, Any]], repo: tuple[Path, Path]
) -> None:
    work, mirror = repo
    base._git(work, "checkout", "-q", base.BRANCH)
    (work / "out").mkdir()
    (work / REPORT_PATH).write_text(REPORT.read_text())
    base._git(work, "add", "-A")
    base._git(work, "commit", "-q", "-m", "a report of its own")
    base._git(work, "push", "-q", str(mirror), base.BRANCH)

    assert facts(_policy("true"))["reason"] == "report_missing: the command exited 0"


def _declare(work: Path, mirror: Path, command: str) -> None:
    block = json.dumps({"command": command, "report_path": REPORT_PATH, "timeout_seconds": 60})
    base._set_policy(work, mirror, f"{base.POLICY}mutation: {block}\n")


async def test_survivors_reach_the_reviewer_and_the_run_and_block_nothing(
    factory: sessionmaker[Session], repo: tuple[Path, Path], reviewer: base.Reviewer
) -> None:
    work, mirror = repo
    _declare(work, mirror, WRITES)
    run_id = base._seed(factory, base._git(mirror, "rev-parse", base.BRANCH))
    base._configure_review(factory, run_id)

    result = await base._checks(factory, run_id)

    assert result.all_passed and "mutation" not in result.results
    [request] = reviewer.clients[0].requests
    assert "- MARKER:1 BooleanLiteral -> false" in str(request.system)
    assert '- MARKER:1 StringLiteral -> "" (no test runs this line)' in str(request.system)
    [attempt] = base._recorded(factory, run_id)
    assert (attempt["mutation"]["status"], attempt["mutation"]["survived"]) == ("ran", 1)


async def test_a_failed_mutation_run_leaves_the_checks_as_they_were(
    factory: sessionmaker[Session], repo: tuple[Path, Path], reviewer: base.Reviewer
) -> None:
    work, mirror = repo
    _declare(work, mirror, "exit 9")
    run_id = base._seed(factory, base._git(mirror, "rev-parse", base.BRANCH))
    base._configure_review(factory, run_id)

    result = await base._checks(factory, run_id)

    assert result.all_passed
    assert "Mutation testing" not in str(reviewer.clients[0].requests[0].system)
    [attempt] = base._recorded(factory, run_id)
    assert attempt["mutation"]["status"] == "not_run"


async def test_the_change_cannot_declare_its_own_mutation_command(
    factory: sessionmaker[Session], repo: tuple[Path, Path], reviewer: base.Reviewer
) -> None:
    """The block is the base branch's: the one the change adds is never run."""
    work, mirror = repo
    base._git(work, "checkout", "-q", base.BRANCH)
    policy = work / ".scf" / "policy.yaml"
    block = json.dumps({"command": WRITES, "report_path": REPORT_PATH})
    policy.write_text(f"{base.POLICY}mutation: {block}\n")
    base._git(work, "commit", "-q", "-am", "its own mutation command")
    base._git(work, "push", "-q", str(mirror), base.BRANCH)
    run_id = base._seed(factory, base._git(mirror, "rev-parse", base.BRANCH))
    base._configure_review(factory, run_id)

    await base._checks(factory, run_id)

    [attempt] = base._recorded(factory, run_id)
    assert attempt["mutation"] == {"status": "none_declared"}
