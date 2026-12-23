"""Tool registry with policy-checked dispatch.

A :class:`Tool` wraps a side-effecting handler and declares the *policy action*
it performs (e.g. ``write_code``) so the runtime's policy gate can decide whether
the call is allowed before dispatch. The registry is pluggable: callers register
their own tools (filesystem, tests, PRs, MCP) and a deterministic set of fakes in
tests. Built-in read/write helpers scoped to a sandbox root are provided via
:func:`default_tool_registry`.
"""

from __future__ import annotations

import json
import re
import subprocess
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from scf_agent.interrupts import raise_if_out_of_time
from scf_agent.sandbox.worktree import checkout_git, stage_all
from scf_contracts import CommandOutput
from scf_contracts.attestation import AssistanceIdentity
from scf_contracts.dtos import CommitIdentity
from scf_contracts.legacy_names import LEGACY_RUN_TRAILER, RUN_TRAILER

__all__ = [
    "FINISH_TOOL",
    "FINISH_TOOL_SCHEMA",
    "CommandRunner",
    "GitHubCIClient",
    "Tool",
    "ToolHandler",
    "ToolRegistry",
    "ToolResult",
    "agent_tool_belt",
    "default_tool_registry",
]

#: The control tool a model calls to finish the run and report its result.
FINISH_TOOL = "finish"

#: ``finish`` as advertised to the model: a live provider only calls tools named in
#: the request, so without it a real model could never report what the runtime reads.
FINISH_TOOL_SCHEMA: dict[str, Any] = {
    "name": FINISH_TOOL,
    "description": "End the run and report its result. Call it once, when the work is done.",
    "input_schema": {
        "type": "object",
        "properties": {
            "output": {"type": "string", "description": "What was done."},
            "summary": {"type": "string"},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "acceptance_criteria_satisfied": {
                "type": "array",
                "items": {"type": "string"},
                "description": "The acceptance criterion ids this change satisfies.",
            },
            "criterion_proof": {
                "type": "object",
                "description": 'Each criterion id to {"kind": ..., "tests": [...]}.',
                "additionalProperties": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": ["change", "keep", "check", "person"]},
                        "tests": {"type": "array", "items": {"type": "string"}},
                        "check": {"type": "string"},
                    },
                },
            },
            "needs_human": {"type": "boolean"},
            "risks": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["output"],
    },
}


@dataclass
class ToolResult:
    """The outcome of dispatching a tool."""

    ok: bool
    output: str = ""
    error: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


ToolHandler = Callable[[dict[str, Any]], ToolResult]


@dataclass
class Tool:
    """A registered tool: a named handler plus its policy action."""

    name: str
    handler: ToolHandler
    action: str | None = None
    description: str = ""
    #: Optional JSON Schema for the tool's parameters, advertised to real model
    #: providers so they emit well-formed tool arguments (HARD-02). ``None`` keeps
    #: the legacy name+description-only schema shape.
    input_schema: dict[str, Any] | None = None

    @property
    def policy_action(self) -> str:
        """The action string the policy gate evaluates (defaults to the name)."""
        return self.action or self.name

    def run(self, arguments: dict[str, Any]) -> ToolResult:
        return self.handler(arguments)


class ToolRegistry:
    """A name -> :class:`Tool` registry with safe dispatch."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> Tool:
        if tool.name in self._tools:
            raise ValueError(f"tool already registered: {tool.name}")
        self._tools[tool.name] = tool
        return tool

    def add(
        self,
        name: str,
        handler: ToolHandler,
        *,
        action: str | None = None,
        description: str = "",
        input_schema: dict[str, Any] | None = None,
    ) -> Tool:
        return self.register(
            Tool(
                name=name,
                handler=handler,
                action=action,
                description=description,
                input_schema=input_schema,
            )
        )

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def has(self, name: str) -> bool:
        return name in self._tools

    def names(self) -> list[str]:
        return list(self._tools)

    def action_for(self, name: str) -> str:
        tool = self._tools.get(name)
        return tool.policy_action if tool is not None else name

    def schemas(self) -> list[dict[str, Any]]:
        """Tool schemas advertised to the model in a request.

        ``input_schema`` is included only for tools that declare one, so the
        legacy ``{name, description}`` shape is preserved for tools that don't
        (backward-compatible with existing callers/tests).
        """
        out: list[dict[str, Any]] = []
        for t in self._tools.values():
            schema: dict[str, Any] = {"name": t.name, "description": t.description}
            if t.input_schema is not None:
                schema["input_schema"] = t.input_schema
            out.append(schema)
        return out

    def dispatch(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            return ToolResult(ok=False, error=f"unknown_tool: {name}")
        try:
            return tool.run(arguments)
        except Exception as exc:
            raise_if_out_of_time(exc)
            # Surface any handler failure as a structured result, not a crash.
            return ToolResult(ok=False, error=f"{type(exc).__name__}: {exc}")


def _resolve(root: Path, raw: object) -> Path:
    """Resolve ``raw`` under ``root``, rejecting path traversal outside it."""
    candidate = (root / str(raw)).resolve()
    root_resolved = root.resolve()
    if root_resolved != candidate and root_resolved not in candidate.parents:
        raise ValueError(f"path escapes sandbox root: {raw!r}")
    return candidate


def default_tool_registry(root: str | Path | None = None) -> ToolRegistry:
    """A registry of safe, side-effect-scoped built-in tools.

    Filesystem tools are confined to ``root`` (the sandbox/worktree). No network
    or subprocess tools are registered by default.
    """
    registry = ToolRegistry()

    if root is not None:
        base = Path(root)

        def read_file(args: dict[str, Any]) -> ToolResult:
            path = _resolve(base, args.get("path", ""))
            if not path.is_file():
                return ToolResult(ok=False, error=f"not a file: {args.get('path')}")
            text = path.read_text()
            if args.get("offset") is None and args.get("limit") is None:
                return ToolResult(ok=True, output=text)
            lines = text.splitlines(keepends=True)
            start = max(int(args.get("offset") or 1), 1) - 1
            limit = args.get("limit")
            chunk = lines[start : start + int(limit) if limit is not None else None]
            return ToolResult(ok=True, output="".join(chunk), data={"total_lines": len(lines)})

        def write_file(args: dict[str, Any]) -> ToolResult:
            path = _resolve(base, args.get("path", ""))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(args.get("content", "")))
            return ToolResult(ok=True, output=f"wrote {args.get('path')}")

        def edit_file(args: dict[str, Any]) -> ToolResult:
            path = _resolve(base, args.get("path", ""))
            if not path.is_file():
                return ToolResult(ok=False, error=f"not a file: {args.get('path')}")
            old, new = str(args.get("old_text", "")), str(args.get("new_text", ""))
            if not old:
                return ToolResult(ok=False, error="old_text is required")
            # newline="": keep the file's own line endings, so only the edited text changes.
            text = path.read_text(newline="")
            if "\r\n" in text:
                old, new = (s.replace("\r\n", "\n").replace("\n", "\r\n") for s in (old, new))
            count = text.count(old)
            if count == 0:
                return ToolResult(
                    ok=False,
                    error=f"old_text not found in {args.get('path')}: read the file and copy "
                    "the text exactly, including whitespace",
                )
            if count > 1 and not args.get("replace_all"):
                return ToolResult(
                    ok=False,
                    error=f"old_text matches {count} places in {args.get('path')}: add "
                    "surrounding lines so it matches once, or set replace_all",
                )
            path.write_text(text.replace(old, new), newline="")
            return ToolResult(
                ok=True,
                output=f"replaced {count} match{'es' if count > 1 else ''} in {args.get('path')}",
                data={"replacements": count},
            )

        def list_dir(args: dict[str, Any]) -> ToolResult:
            path = _resolve(base, args.get("path", "."))
            if not path.is_dir():
                return ToolResult(ok=False, error=f"not a directory: {args.get('path')}")
            names = sorted(p.name for p in path.iterdir())
            return ToolResult(ok=True, output="\n".join(names), data={"entries": names})

        _path_schema = {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Repo-relative path"}},
            "required": ["path"],
        }
        _write_schema = {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repo-relative path"},
                "content": {"type": "string", "description": "File contents to write"},
            },
            "required": ["path", "content"],
        }
        _read_schema = {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repo-relative path"},
                "offset": {"type": "integer", "minimum": 1, "description": "First line, from 1"},
                "limit": {"type": "integer", "minimum": 0, "description": "Most lines to return"},
            },
            "required": ["path"],
        }
        _edit_schema = {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repo-relative path"},
                "old_text": {
                    "type": "string",
                    "description": "Exact text to replace, with enough lines to match once",
                },
                "new_text": {"type": "string", "description": "Text to put in its place"},
                "replace_all": {
                    "type": "boolean",
                    "description": "Replace every match instead of requiring exactly one",
                },
            },
            "required": ["path", "old_text", "new_text"],
        }
        registry.add(
            "read_file",
            read_file,
            action="read_repo",
            description="Read a repo file; for a large one, pass offset and limit to read "
            "only those lines",
            input_schema=_read_schema,
        )
        registry.add(
            "write_file",
            write_file,
            action="write_code",
            description="Create a new file or replace a whole file. "
            "To change part of an existing file, use edit_file instead",
            input_schema=_write_schema,
        )
        registry.add(
            "edit_file",
            edit_file,
            action="write_code",
            description="Change an existing file by replacing exact text (old_text) with "
            "new_text, without rewriting the file. Prefer it to write_file for every existing "
            "file, large ones above all. old_text must match exactly once unless replace_all is "
            "set; to insert, include a neighbouring line in both old_text and new_text",
            input_schema=_edit_schema,
        )
        registry.add(
            "list_dir",
            list_dir,
            action="read_repo",
            description="List a directory",
            input_schema=_path_schema,
        )

    return registry


#: Runs one exact ``policy.commands`` string inside the run's sandbox. The model
#: picks *which* declared command runs, never the command text.
CommandRunner = Callable[[str], CommandOutput]


class GitHubCIClient(Protocol):
    """The injected integration SDK transport; credentials stay outside the sandbox."""

    def _request(
        self,
        method: str,
        path: str,
        *,
        action: str | None = None,
        repo: str | None = None,
        **kwargs: Any,
    ) -> Any: ...

    @staticmethod
    def _raise_for_status(resp: Any) -> None: ...


_SEARCH_MAX_MATCHES = 200
_SEARCH_MAX_FILE_BYTES = 1_000_000
_SEARCH_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", ".mypy_cache"})
_OUTPUT_TAIL_LINES = 400
#: Lines SCF writes itself, dropped from an agent's message (#214). Only a person
#: certifies the DCO, so an agent commit never carries ``Signed-off-by``.
_OWNED_LINE = re.compile(
    rf"\s*(signed-off-by|assisted-by|{RUN_TRAILER}|{LEGACY_RUN_TRAILER})\s*:", re.IGNORECASE
)
#: Where ``git interpret-trailers`` and ``git am`` end a commit message: a line after it
#: would hide the trailers SCF appends.
_DIVIDER = re.compile(r"---(\s|$)")


def _owned(line: str) -> bool:
    """Whether ``line`` is one SCF writes, read as GitHub renders it: invisible format
    characters (Unicode ``Cf``, such as a zero-width space or a BOM) are ignored."""
    return bool(_OWNED_LINE.match("".join(c for c in line if unicodedata.category(c) != "Cf")))


#: Keys looked up in ``policy.commands`` for each command tool, first match wins.
#: ``run_tests`` falls back to the policy's ``tests_command`` (#1070).
_COMMAND_TOOLS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("run_tests", ("test", "tests"), "Run the repository's declared test command"),
    ("run_lint", ("lint",), "Run the repository's declared lint command"),
    ("run_typecheck", ("typecheck", "type_check"), "Run the repository's declared type check"),
)


def _tail(text: str, lines: int = _OUTPUT_TAIL_LINES) -> str:
    return "\n".join(text.splitlines()[-lines:])


def _repository(root: Path) -> Path | None:
    """The repository ``root`` is a checkout of, or ``None`` when it is none."""
    found = subprocess.run(  # nosec B603 B607  # git with an argv list; no shell
        ["git", "-C", str(root), "rev-parse", "--absolute-git-dir"], capture_output=True, text=True
    )
    return Path(found.stdout.strip()) if found.returncode == 0 else None


def agent_tool_belt(
    root: str | Path,
    *,
    run_id: str,
    model: str | Callable[[], str | None] | None = None,
    commands: Mapping[str, str] | None = None,
    tests_command: str | None = None,
    run_command: CommandRunner | None = None,
    ci_client: GitHubCIClient | None = None,
    ci_repo: str | None = None,
    git_dir: str | Path | None = None,
    identity: CommitIdentity | None = None,
) -> ToolRegistry:
    """The tools a code-changing agent gets on the main paths (spec G §3.2).

    Everything acts inside ``root`` (the run's worktree). Command tools exist
    only for commands the repository declares in ``.scf/policy.yaml`` and only
    when a sandbox ``run_command`` is supplied. ``git_commit`` commits locally
    with hooks disabled; pushing and opening PRs happen in the run finalizer,
    never from a tool (ADR-0014). Each commit carries ``Assisted-by:`` (the agent
    and ``model``, the agent alone when the model is unknown; a callable names the one
    that runs at each commit, as a run may fall back to another, #944) and ``Scf-Run:``
    trailers, and never ``Signed-off-by`` (#214); its author is ``identity``, the
    policy's ``commit_identity`` (#640). Optional CI reads use a host-side
    integration client bound to one repository; no client or credentials enter the
    sandbox. ``git_commit`` names ``git_dir``, the checkout's repository recorded when
    the worktree was made; without one it is the repository ``root`` names now, before
    any tool runs.
    """
    author = identity or CommitIdentity()
    base = Path(root)
    repository = Path(git_dir) if git_dir else _repository(base)
    registry = default_tool_registry(base)

    def search_code(args: dict[str, Any]) -> ToolResult:
        needle = str(args.get("query", ""))
        if not needle:
            return ToolResult(ok=False, error="query is required")
        start = _resolve(base, args.get("path", "."))
        matches: list[str] = []
        for path in sorted(start.rglob("*")):
            if len(matches) >= _SEARCH_MAX_MATCHES:
                break
            rel = path.relative_to(base)
            if not path.is_file() or set(rel.parts) & _SEARCH_SKIP_DIRS:
                continue
            try:
                _resolve(base, rel)  # a link inside the tree may point anywhere
            except ValueError:
                continue
            if path.stat().st_size > _SEARCH_MAX_FILE_BYTES:
                continue
            try:
                text = path.read_text()
            except (UnicodeDecodeError, OSError):
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                if needle in line:
                    matches.append(f"{rel}:{number}: {line.strip()[:200]}")
                    if len(matches) >= _SEARCH_MAX_MATCHES:
                        break
        return ToolResult(
            ok=True,
            output="\n".join(matches) or "no matches",
            data={"matches": len(matches), "capped": len(matches) >= _SEARCH_MAX_MATCHES},
        )

    registry.add(
        "search_code",
        search_code,
        action="read_repo",
        description="Find lines containing a literal string in the repository",
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Literal text to find"},
                "path": {"type": "string", "description": "Repo-relative directory"},
            },
            "required": ["query"],
        },
    )

    declared = dict(commands or {})
    if run_command is not None:
        for tool_name, keys, description in _COMMAND_TOOLS:
            command = next((declared[k] for k in keys if declared.get(k)), None)
            if tool_name == "run_tests":
                command = command or tests_command
            if not command:
                continue

            def run_declared(_: dict[str, Any], command: str = command) -> ToolResult:
                out = run_command(command)
                status = "timed out" if out.timed_out else f"exit {out.exit_code}"
                return ToolResult(
                    ok=True,
                    output=f"{status}\n{_tail(out.stdout + out.stderr)}",
                    data={"exit_code": out.exit_code, "timed_out": out.timed_out},
                )

            registry.add(
                tool_name,
                run_declared,
                action="run_tests",
                description=description,
                input_schema={"type": "object", "properties": {}},
            )

    def git_commit(args: dict[str, Any]) -> ToolResult:
        lines = str(args.get("message", "")).splitlines()
        removed = [line.strip() for line in lines if _owned(line)]
        message = "\n".join(line for line in lines if not _owned(line)).strip()
        if not message:
            return ToolResult(ok=False, error="message is required")
        if any(_DIVIDER.match(line) for line in message.splitlines()):
            return ToolResult(
                ok=False,
                error="a line starting with '---' ends a commit message for git, which would "
                "hide its trailers: remove that line or rewrite it, then commit again",
            )
        if repository is None:
            return ToolResult(ok=False, error=f"{base} is not a git checkout")
        git = [
            *checkout_git(base, repository),
            "-c", f"user.name={author.name}",
            "-c", f"user.email={author.email}",
        ]  # fmt: skip
        stage_all(base, repository)
        # Index against HEAD only: a new submodule commit counts, and no submodule is examined.
        staged = subprocess.run(
            [*git, "diff", "--cached", "--quiet", "--ignore-submodules=none"], capture_output=True
        )
        if staged.returncode == 0:
            return ToolResult(ok=False, error="nothing to commit")
        running = model() if callable(model) else model
        assistance = AssistanceIdentity(model=running or None).trailer
        trailers = f"Assisted-by: {assistance}\n{RUN_TRAILER}: {run_id}"
        subprocess.run(
            [*git, "commit", "--no-verify", "-m", f"{message}\n\n{trailers}"],
            check=True,
            capture_output=True,
        )
        sha = subprocess.run(
            [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()
        output = f"committed {sha}"
        if removed:
            output = (
                f"removed {len(removed)} line{'s' if len(removed) > 1 else ''} SCF writes "
                f"itself (Signed-off-by, Assisted-by, {RUN_TRAILER}): "
                f"{'; '.join(removed)}\n{output}"
            )
        return ToolResult(ok=True, output=output, data={"sha": sha, "removed_lines": removed})

    registry.add(
        "git_commit",
        git_commit,
        action="write_code",
        description="Commit all changes in the worktree (local only; never pushes)",
        input_schema={
            "type": "object",
            "properties": {"message": {"type": "string", "description": "Commit message"}},
            "required": ["message"],
        },
    )
    if (ci_client is None) != (ci_repo is None):
        raise ValueError("ci_client and ci_repo must be configured together")
    if ci_client is not None and ci_repo is not None:
        _register_ci_tools(registry, ci_client, ci_repo)
    return registry


def _register_ci_tools(registry: ToolRegistry, client: GitHubCIClient, repo: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repo) or repo.split("/")[
        -1
    ] in {".", ".."}:
        raise ValueError("ci_repo must be an owner/repository name")

    def identifier(args: dict[str, Any], key: str) -> int:
        value = args.get(key)
        if set(args) != {key} or type(value) is not int or value <= 0:
            raise ValueError(f"only a positive integer {key} is accepted")
        return value

    def get(path: str, action: str, **kwargs: Any) -> Any:
        response = client._request(
            "GET", f"/repos/{repo}/{path}", action=action, repo=repo, **kwargs
        )
        client._raise_for_status(response)
        return response

    def ci_failures(args: dict[str, Any]) -> ToolResult:
        check_run_id = identifier(args, "check_run_id")
        annotations: list[dict[str, Any]] = []
        # shortcut: inspect at most 200 annotations, add pagination budgets for larger checks.
        for page in (1, 2):
            items = get(
                f"check-runs/{check_run_id}/annotations",
                "ci_failures",
                params={"per_page": 100, "page": page},
            ).json()
            annotations.extend(items[:100])
            if len(items) < 100:
                break
        failures = [a for a in annotations if a.get("annotation_level") in {"failure", "warning"}]
        output = (
            "\n".join(
                f"{a.get('path', '')}:{a.get('start_line', '')}: {a.get('message', '')}"
                for a in failures
            )
            or "no failure annotations"
        )
        if len(annotations) == 200:
            output += "\nAnnotation scan capped at 200; later failures may be omitted."
        return ToolResult(
            ok=True,
            output=f"GitHub {repo} check run {check_run_id}:\n{output}",
            data={
                "repo": repo,
                "check_run_id": check_run_id,
                "failures": failures,
                "capped": len(annotations) == 200,
            },
        )

    def ci_job_log(args: dict[str, Any]) -> ToolResult:
        job_id = identifier(args, "job_id")
        response = get(f"actions/jobs/{job_id}/logs", "ci_job_log", follow_redirects=True)
        return ToolResult(
            ok=True,
            output=f"GitHub {repo} job {job_id}:\n{_tail(response.text)}",
            data={"repo": repo, "job_id": job_id},
        )

    def pr_status(args: dict[str, Any]) -> ToolResult:
        pr_number = identifier(args, "pr_number")
        pr = get(f"pulls/{pr_number}", "pr_status").json()
        sha = pr["head"]["sha"]
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40,64}", sha):
            raise ValueError("invalid PR head SHA")
        checks = get(f"commits/{sha}/check-runs", "pr_status", params={"per_page": 100}).json()
        # shortcut: expose the first 100 check runs, add pagination budgets for larger PRs.
        check_runs = [
            {key: check.get(key) for key in ("id", "name", "status", "conclusion")}
            for check in checks["check_runs"][:100]
        ]
        data = {
            "repo": repo,
            "pr_number": pr_number,
            **{key: pr.get(key) for key in ("state", "draft", "merged", "mergeable")},
            "head_sha": sha,
            "check_runs": check_runs,
            "capped": checks.get("total_count", len(check_runs)) > len(check_runs),
        }
        return ToolResult(ok=True, output=json.dumps(data), data=data)

    for name, handler, key, description in (
        ("ci_failures", ci_failures, "check_run_id", "Read GitHub check failure annotations"),
        ("ci_job_log", ci_job_log, "job_id", "Read the last 400 lines of a GitHub Actions job log"),
        ("pr_status", pr_status, "pr_number", "Read GitHub PR state and its head check runs"),
    ):
        registry.add(
            name,
            handler,
            action="read_repo",
            description=description,
            input_schema={
                "type": "object",
                "properties": {key: {"type": "integer", "minimum": 1}},
                "required": [key],
                "additionalProperties": False,
            },
        )
