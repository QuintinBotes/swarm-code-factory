"""Mutation testing on the changed lines, as advice for the reviewer (#401).

The policy's ``mutation`` block names a command and the report it writes, in the
`mutation-testing-report-schema <https://github.com/stryker-mutator/mutation-testing-elements>`_
JSON that Stryker and other engines produce.
SCF runs the command on the checked commit and keeps the mutants that survive on lines the
change added. Nothing here can fail a run: a report that is missing, malformed or late is
recorded as ``not_run``, never as a pass.
"""

from __future__ import annotations

import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from scf_agent.sandbox import SandboxError, SandboxNetwork
from scf_agent.sandbox.settings import SandboxSettings
from scf_api.observability.redaction import redact_text
from scf_contracts import Policy
from scf_policy.diff_gate import added_lines
from scf_worker.diff_gates import PATCH_FLAGS
from scf_worker.run_workspace import (
    SetupFailed,
    _check_settings,
    _git_out,
    _sandbox_commands,
    activity_deadline,
    detached_worktree,
)

#: The largest report read: it embeds every mutated file's source.
MAX_REPORT_BYTES = 50 * 1024 * 1024
#: The most survivors kept for the reviewer and the attestation; the counts cover them all.
MAX_SURVIVORS = 20
_MAX_TEXT = 200


class _Position(BaseModel):
    line: int = Field(ge=1)


class _Location(BaseModel):
    start: _Position


class _Mutant(BaseModel):
    id: str
    mutatorName: str
    location: _Location
    status: Literal[
        "Killed",
        "Survived",
        "NoCoverage",
        "CompileError",
        "RuntimeError",
        "Timeout",
        "Ignored",
        "Pending",
    ]
    replacement: str | None = None


class _File(BaseModel):
    mutants: list[_Mutant]


class _Report(BaseModel):
    """What SCF reads of the report; the schema's other fields are ignored."""

    schemaVersion: str
    projectRoot: str | None = None
    files: dict[str, _File]


def _unusable(reason: str) -> dict[str, Any]:
    return {"status": "not_run", "reason": reason}


def mutation_facts(
    mirror: Path,
    *,
    base: str,
    head: str,
    policy: Policy,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
) -> dict[str, Any]:
    """The mutants on the lines ``base...head`` adds: ``status`` is ``ran``, ``not_run``
    (with its ``reason``) or ``none_declared``."""
    mutation = policy.mutation
    if mutation is None:
        return {"status": "none_declared"}
    timeout = mutation.timeout_seconds
    if (deadline := activity_deadline()) is not None:
        # The review, the red team and the held-out scenarios still follow in this activity.
        left = int((deadline - datetime.now(UTC)).total_seconds() / 2)
        if left < 1:
            return _unusable("no_time_left")
        timeout = min(timeout, left)
    settings = SandboxSettings.from_env()
    try:
        with detached_worktree(mirror, head, root=settings.worktree_root) as worktree:
            root = worktree.resolve()
            path = root / mutation.report_path
            if not path.parent.resolve().is_relative_to(root):
                return _unusable("report_outside_repository")
            path.unlink(missing_ok=True)  # a committed report says nothing about this run
            with _sandbox_commands(
                worktree,
                policy,
                repo=mirror,
                base=base,
                run_id=run_id,
                workspace_id=workspace_id,
                settings=_check_settings(settings),
                network=SandboxNetwork.NONE,
                timeout_s=timeout,
            ) as (_, run_command, _):
                output = run_command(mutation.command)
            if output.timed_out:
                return _unusable("timed_out")
            # The exit code is not read: an engine exits non-zero under its own threshold.
            if not path.resolve().is_relative_to(root):
                return _unusable("report_outside_repository")
            if not path.is_file():
                return _unusable(f"report_missing: the command exited {output.exit_code}")
            if path.stat().st_size > MAX_REPORT_BYTES:
                return _unusable("report_too_large")
            report = _Report.model_validate_json(path.read_bytes())
            files = _by_repository_path(report)
            if files and not any((root / name).exists() for name in files):
                return _unusable("report_paths_unknown: none is a path from the repository root")
        diff = _git_out(mirror, "diff", *PATCH_FLAGS, f"{base}...{head}")
    except ValidationError:
        return _unusable("report_malformed")
    except SetupFailed as failed:
        return _unusable(failed.reason)
    except (SandboxError, OSError, subprocess.SubprocessError) as exc:
        return _unusable(f"could_not_run: {type(exc).__name__}")
    return _on_changed_lines(files, diff)


def _by_repository_path(report: _Report) -> dict[str, list[_Mutant]]:
    """The mutants by path from the repository root; some engines write absolute paths."""
    files: dict[str, list[_Mutant]] = {}
    for name, file in report.files.items():
        path = PurePosixPath(name)
        if report.projectRoot and path.is_absolute() and path.is_relative_to(report.projectRoot):
            path = path.relative_to(report.projectRoot)
        files.setdefault(str(path), []).extend(file.mutants)
    return files


def _on_changed_lines(files: dict[str, list[_Mutant]], diff: str) -> dict[str, Any]:
    counts = {"Killed": 0, "Survived": 0, "NoCoverage": 0, "Timeout": 0}
    survivors: list[dict[str, Any]] = []
    for path, lines in sorted(added_lines(diff).items()):
        changed = {number for number, _ in lines}
        for mutant in files.get(path, []):
            line = mutant.location.start.line
            if line not in changed:
                continue
            if mutant.status == "Pending":
                return _unusable("report_incomplete: a mutant on a changed line is pending")
            if mutant.status in counts:
                counts[mutant.status] += 1
            if mutant.status in ("Survived", "NoCoverage"):
                survivors.append(
                    {
                        "file": path,
                        "line": line,
                        "mutator": redact_text(mutant.mutatorName)[:_MAX_TEXT],
                        "replacement": redact_text(mutant.replacement or "")[:_MAX_TEXT],
                        "covered": mutant.status == "Survived",
                    }
                )
    return {
        "status": "ran",
        "killed": counts["Killed"],
        "survived": counts["Survived"],
        "no_coverage": counts["NoCoverage"],
        "timed_out": counts["Timeout"],
        "survivors": survivors[:MAX_SURVIVORS],
    }


__all__ = ["MAX_REPORT_BYTES", "MAX_SURVIVORS", "mutation_facts"]
