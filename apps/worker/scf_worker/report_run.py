"""A report run: the agent reads and measures a repository and writes a report (#649).

It has no branch, commit or pull request. The worker checks the run's pinned commit out
in a detached worktree, the sandbox mounts that read-only, and the agent gets only tools
that read it and one that runs the commands the repository declares.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from scf_agent.sandbox.selection import resolve_sandbox_kind
from scf_agent.sandbox.settings import SandboxSettings
from scf_agent.tools import ToolRegistry, ToolResult
from scf_contracts import AgentObjective, AgentRunResult, CommandOutput, RunStatus, SandboxKind
from scf_worker.review import reviewer_tools
from scf_worker.review_rules import policy_at, policy_ref
from scf_worker.run_workspace import (
    RunWorkspace,
    _sandbox_commands,
    _tail,
    check_toolchains,
    detached_worktree,
)

__all__ = ["finish_report", "report_workspace"]


@contextmanager
def report_workspace(
    objective: AgentObjective,
    *,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    settings: SandboxSettings | None = None,
) -> Iterator[RunWorkspace | None]:
    """Yield a read-only workspace, or ``None`` when no repository was resolved.

    The worktree tier runs host processes and can keep nothing read-only, so commands
    run in a container at least, whatever the stack's own tier.
    """
    repo_path = objective.context.get("repo_path")
    if not repo_path:
        yield None
        return
    settings = settings or SandboxSettings.from_env()
    settings = settings.model_copy(
        update={
            "kind": resolve_sandbox_kind(settings.kind, SandboxKind.CONTAINER),
            "read_only_workspace": True,
        }
    )
    mirror, commit = Path(str(repo_path)), policy_ref(objective)
    policy = policy_at(mirror, commit)
    with detached_worktree(mirror, commit, root=settings.worktree_root) as tree:
        tools = reviewer_tools(tree)
        if policy is None or not policy.commands:
            yield RunWorkspace(tree, "", tools, base_commit=commit)
            return
        with _sandbox_commands(
            tree,
            policy,
            repo=mirror,
            base=objective.primary_repo_target.base_branch
            if objective.primary_repo_target
            else None,
            run_id=run_id,
            workspace_id=workspace_id,
            settings=settings,
        ) as (kind, run_command, setup):
            check_toolchains(policy, run_command)  # before any model call (#528)
            _add_run_command(tools, policy.commands, run_command)
            yield RunWorkspace(tree, "", tools, base_commit=commit, sandbox_kind=kind, setup=setup)


def _add_run_command(
    tools: ToolRegistry, commands: Mapping[str, str], run_command: Callable[[str], CommandOutput]
) -> None:
    """The model picks which declared command runs, never the command's text (ADR-0014)."""
    names = list(commands)

    def run(args: dict[str, Any]) -> ToolResult:
        name = args.get("name")
        if name not in names:
            return ToolResult(ok=False, error=f"not a declared command; name one of {names}")
        out = run_command(commands[name])
        status = "timed out" if out.timed_out else f"exit {out.exit_code}"
        return ToolResult(
            ok=True,
            output=f"{status} in {out.duration_ms} ms\n{_tail(out.stdout, out.stderr)}",
            data={
                "exit_code": out.exit_code,
                "timed_out": out.timed_out,
                "duration_ms": out.duration_ms,
            },
        )

    tools.add(
        "run_command",
        run,
        action="run_tests",
        description="Run one command the repository declares; the checkout is read-only",
        input_schema={
            "type": "object",
            "properties": {"name": {"type": "string", "enum": names}},
            "required": ["name"],
        },
    )


def finish_report(result: AgentRunResult, workspace: RunWorkspace | None) -> None:
    """Record the report the agent finished with: without one, the run did not do its work."""
    if workspace is not None and workspace.sandbox_kind is not None:
        result.artifacts["sandbox_kind"] = workspace.sandbox_kind.value
    if result.status is not RunStatus.SUCCEEDED:
        return
    report = (result.output or "").strip()
    if not report:
        result.status, result.error = RunStatus.FAILED, "no_report: the run finished without one"
        return
    result.artifacts["report"] = {
        "markdown": report,
        "commit": workspace.base_commit if workspace else None,
    }
