"""Prove each acceptance criterion with a test that fails before the change and passes after (#384).

The builder maps each criterion to the tests that prove it (``criterion_proof`` in its
finish report); the gate does not trust the map. A ``change`` criterion's tests must
fail on the merge base, with the head's test files laid over it, and pass on the head
commit. A ``keep`` criterion's tests must pass on both. Each test runs alone, as the
repository's ``tests_command`` with the test appended, in the sandbox the declared
checks get, with no network. Only the exit status is read, never the output.

A ``check`` criterion is proven by a declared command, or the policy's end-to-end check
(``e2e``), that passed on the head in the same run. A ``person`` criterion is not run and
not proven: it waits for a person.
Anything else, including an error, leaves the criterion unproven with its reason.
"""

from __future__ import annotations

import functools
import re
import shlex
import subprocess  # nosec B404  # runs the declared test command as an argv list, never a shell
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from scf_agent.sandbox import SandboxError
from scf_contracts import Policy, SandboxNetwork
from scf_contracts.env import getenv
from scf_worker.held_out_check import _overlay
from scf_worker.run_workspace import (
    E2E_CHECK,
    _git_out,
    _sandbox_commands,
    detached_worktree,
    file_at,
)

__all__ = [
    "MAX_TESTS_PER_CRITERION",
    "NO_TESTS_COMMAND",
    "PROVEN",
    "TEST_GLOBS",
    "UNPROVEN",
    "WAITING_FOR_PERSON",
    "CriterionResult",
    "changed_test_files",
    "proof_budget",
    "proof_summary",
    "prove_criteria",
    "single_test_command",
]

#: The files the head adds or changes that count as test files: laid over the base.
TEST_GLOBS = ("tests/**", "**/test_*.py", "**/*_test.*", "**/*.test.*", "**/*.spec.*")
KINDS = frozenset({"change", "keep", "check", "person"})
#: The most tests one criterion may map; more leaves it ``could_not_run``.
MAX_TESTS_PER_CRITERION = 10
#: The whole proof's time limit when ``SCF_CRITERION_PROOF_BUDGET_SECONDS`` is unset.
DEFAULT_BUDGET_SECONDS = 900

#: A criterion's verdict.
PROVEN = "proven"
UNPROVEN = "unproven"
WAITING_FOR_PERSON = "waiting_for_person"

#: Why the gate paused for a person: the repository declares no ``tests_command``.
NO_TESTS_COMMAND = "no_tests_command"
#: Why a criterion is unproven.
PASSED_BEFORE = "passed_before"
FAILED_BEFORE = "failed_before"
FAILED_AFTER = "failed_after"
COULD_NOT_RUN = "could_not_run"
INVALID_MAP = "invalid_map"
NOT_MAPPED = "not_mapped"
INVALID_TEST_ID = "invalid_test_id"
TEST_NOT_IN_HEAD = "test_not_in_head"
CHECK_NOT_PASSED = "check_not_passed"
#: The shell's exit statuses for a command it could not run: not executable, not found.
_CANNOT_START = frozenset({126, 127})


def proof_budget() -> int:
    """``SCF_CRITERION_PROOF_BUDGET_SECONDS`` — the most the whole proof may run."""
    raw = getenv("SCF_CRITERION_PROOF_BUDGET_SECONDS", "").strip()
    return int(raw) if raw else DEFAULT_BUDGET_SECONDS


def single_test_command(tests_command: str, test_id: str) -> str:
    """``tests_command`` with ``test_id`` appended as one argument.

    A test id that is absolute, contains ``..`` or starts with ``-`` (an option to the
    runner) is refused with ``ValueError``.
    """
    if not test_id or test_id.startswith(("/", "\\", "-")) or ".." in test_id:
        raise ValueError(f"test id {test_id!r} is refused")
    return f"{tests_command} {shlex.quote(test_id)}"


@dataclass(frozen=True)
class CriterionResult:
    """One criterion's proof, as the run records it."""

    id: str
    kind: str
    tests: list[str] = field(default_factory=list)
    #: Each test's exit status on the base and on the head; ``None`` when it did not run.
    before: list[int | None] = field(default_factory=list)
    after: list[int | None] = field(default_factory=list)
    verdict: str = UNPROVEN
    reason: str | None = None


def changed_test_files(repo: Path, base: str, head: str) -> list[str]:
    """The test files (:data:`TEST_GLOBS`) that ``head`` adds or changes since ``base``."""
    changed = _git_out(
        repo, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=AM", base, head
    )
    return [
        path
        for path in filter(None, changed.split("\0"))
        if any(PurePosixPath(path).full_match(glob) for glob in TEST_GLOBS)
    ]


def _entries(raw: Any, ids: list[str]) -> dict[str, tuple[str, list[str], str | None]] | None:
    """The map as ``{criterion id: (kind, tests, check)}``; ``None`` when it is invalid.

    An unknown criterion id, or an entry of the wrong shape, invalidates the whole map.
    """
    if not isinstance(raw, dict) or not set(raw) <= set(ids):
        return None
    entries: dict[str, tuple[str, list[str], str | None]] = {}
    for cid, entry in raw.items():
        if not isinstance(entry, dict):
            return None
        kind, tests, check = entry.get("kind", "change"), entry.get("tests", []), entry.get("check")
        if (
            kind not in KINDS
            or not isinstance(tests, list)
            or not all(isinstance(t, str) for t in tests)
            or not isinstance(check, str | None)
        ):
            return None
        entries[cid] = (kind, tests, check)
    return entries


def _refused(repo: Path, head: str, tests_command: str, tests: list[str]) -> str | None:
    """Why ``tests`` cannot prove anything before they run; ``None`` when they can run."""
    if not tests:
        return NOT_MAPPED
    if len(tests) > MAX_TESTS_PER_CRITERION:
        return COULD_NOT_RUN
    for test in tests:
        try:
            single_test_command(tests_command, test)
        except ValueError:
            return INVALID_TEST_ID
        if not any(_in_tree(repo, head, path) for path in _test_paths(test)):
            return f"{TEST_NOT_IN_HEAD}: {test.split('::')[0]}"
    return None


def _test_paths(test: str) -> list[str]:
    """Where ``test`` may live in the tree, most specific first.

    A pytest id is a path (``tests/test_a.py::test_b``). A dotted unittest id
    (``tests.test_a.ATests.test_b``) lives in the module its longest prefix names.
    Vitest and others name a test by its line (``src/a.test.ts:12``).
    """
    path = re.sub(r"(:\d+)+$", "", test.split("::")[0])
    if "/" in path or path.endswith(".py") or "." not in path:
        return [path]
    parts = path.split(".")
    return [path, *("/".join(parts[:i]) + ".py" for i in range(len(parts), 0, -1))]


def _in_tree(repo: Path, head: str, path: str) -> bool:
    try:
        _git_out(repo, "cat-file", "-e", f"{head}:{path}")
    except subprocess.CalledProcessError:
        return False
    return True


def _run_tests(
    repo: Path,
    commit: str,
    tests: list[str],
    *,
    overlay_from: str | None,
    base: str,
    policy: Policy,
    tests_command: str,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    deadline: float,
) -> dict[str, int | None]:
    """Each test's exit status on a fresh worktree of ``commit``; ``None`` when it did not run.

    With ``overlay_from``, that commit's test files are laid over the worktree once its
    sandbox is set up.
    """
    codes: dict[str, int | None] = dict.fromkeys(tests)
    try:
        with (
            detached_worktree(repo, commit) as worktree,
            _sandbox_commands(
                worktree,
                policy,
                repo=repo,
                base=base,
                run_id=run_id,
                workspace_id=workspace_id,
                settings=None,
                network=SandboxNetwork.NONE,  # whatever the policy asks for
                timeout_s=max(1, int(deadline - time.monotonic())),
            ) as (_, run_command, _),
        ):
            if overlay_from is not None:
                files = changed_test_files(repo, commit, overlay_from)
                _overlay(
                    worktree,
                    [{"path": p, "content": file_at(repo, overlay_from, p)} for p in files],
                )
            for test in tests:
                if time.monotonic() >= deadline:
                    break  # the rest stay unrun: could_not_run, never proven
                output = run_command(single_test_command(tests_command, test))
                codes[test] = None if output.timed_out else output.exit_code
    except (SandboxError, OSError, ValueError, subprocess.SubprocessError):
        pass  # what did not run stays None
    return codes


def _verdict_reason(kind: str, before: list[int | None], after: list[int | None]) -> str | None:
    """Why a ``change`` or ``keep`` criterion is unproven; ``None`` when it is proven."""
    if any(code is None or code in _CANNOT_START for code in [*before, *after]):
        return COULD_NOT_RUN
    if kind == "change" and any(code == 0 for code in before):
        return PASSED_BEFORE
    if kind == "keep" and any(code != 0 for code in before):
        return FAILED_BEFORE
    if any(code != 0 for code in after):
        return FAILED_AFTER
    return None


def prove_criteria(
    repo: Path,
    *,
    base: str,
    head: str,
    criteria: list[str],
    proof_map: Any,
    policy: Policy,
    passed_checks: Iterable[str],
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> list[CriterionResult]:
    """Each of ``criteria``'s proof on ``head``, in order, from the builder's ``proof_map``.

    ``policy`` must declare ``tests_command``; ``passed_checks`` names the checks that
    passed on ``head`` in this run. Tests run on a worktree of the merge base of
    ``base`` and ``head``, with the head's test files laid over it, and on ``head``.
    """
    tests_command = policy.tests_command
    assert tests_command  # the caller pauses for a person without one
    entries = _entries({} if proof_map is None else proof_map, criteria)
    if entries is None:
        return [CriterionResult(cid, "change", reason=INVALID_MAP) for cid in criteria]
    # The journeys (#404) prove a criterion only when they ran: a skipped run is no pass.
    declared = {*policy.commands, *([E2E_CHECK] if policy.e2e else [])}
    passed = set(passed_checks) & declared
    results: dict[str, CriterionResult] = {}
    to_run: list[str] = []
    for cid in criteria:
        if cid not in entries:
            results[cid] = CriterionResult(cid, "change", reason=NOT_MAPPED)
            continue
        kind, tests, check = entries[cid]
        if kind == "person":
            results[cid] = CriterionResult(cid, kind, tests, verdict=WAITING_FOR_PERSON)
        elif kind == "check":
            proven = check in passed
            results[cid] = CriterionResult(
                cid,
                kind,
                [check] if check else [],
                verdict=PROVEN if proven else UNPROVEN,
                reason=None if proven else CHECK_NOT_PASSED,
            )
        elif reason := _refused(repo, head, tests_command, tests):
            results[cid] = CriterionResult(cid, kind, tests, reason=reason)
        else:
            to_run.append(cid)
    tests = sorted({t for cid in to_run for t in entries[cid][1]})
    if tests:
        merge_base = _git_out(repo, "merge-base", base, head).strip()
        run = functools.partial(
            _run_tests,
            repo,
            tests=tests,
            base=base,
            policy=policy,
            tests_command=tests_command,
            run_id=run_id,
            workspace_id=workspace_id,
            deadline=time.monotonic() + (policy.proof_timeout_seconds or proof_budget()),
        )
        before = run(merge_base, overlay_from=head)
        after = run(head, overlay_from=None)
        for cid in to_run:
            kind, mapped, _ = entries[cid]
            codes_before = [before[t] for t in mapped]
            codes_after = [after[t] for t in mapped]
            reason = _verdict_reason(kind, codes_before, codes_after)
            results[cid] = CriterionResult(
                cid,
                kind,
                mapped,
                codes_before,
                codes_after,
                verdict=UNPROVEN if reason else PROVEN,
                reason=reason,
            )
    return [results[cid] for cid in criteria]


def proof_summary(results: list[CriterionResult]) -> str:
    """The proof as the builder's next attempt reads it: each unproven criterion and why."""
    lines = [f"- {r.id}: {r.reason}" for r in results if r.verdict == UNPROVEN]
    waiting = [r.id for r in results if r.verdict == WAITING_FOR_PERSON]
    proven = sum(r.verdict == PROVEN for r in results)
    head = f"{proven} of {len(results)} acceptance criteria proven"
    if waiting:
        head += f"; waiting for a person: {', '.join(waiting)}"
    return "\n".join([head, *lines])
