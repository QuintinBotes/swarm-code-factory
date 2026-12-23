"""Give an agent run a workspace it can act in (spec G §3.3).

For an objective whose ``context["repo_path"]`` names a local clone the worker
can reach, this creates a dedicated git worktree on a run branch, resolves the
sandbox from workspace settings strengthened by the repo's
``.scf/policy.yaml`` (never weakened), opens one sandbox session for the whole
run, and builds the main-path tool belt over it. Declared ``policy.commands``
run inside that session; the model only chooses which one.

The worktree is removed afterwards but the run branch and its commits stay in
the clone, so the finalizer (G2) can push them. :func:`remove_run_worktrees`
removes a worktree a crashed or cancelled run left behind (``scf.cleanup_worktree``).
"""

from __future__ import annotations

import asyncio
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, cast

from temporalio import activity

from scf_agent.sandbox import (
    AGENTS_MD_MAX_BYTES,
    INSTRUCTION_FILENAMES,
    SandboxError,
    SandboxStartupError,
    WorktreeSandbox,
    _git,
    build_sandbox_provider,
    own_repository,
    resolve_sandbox_settings,
    worktree_git_dir,
)
from scf_agent.sandbox.settings import SandboxSettings, sandbox_toolchain
from scf_agent.tools import Tool, ToolRegistry, ToolResult, agent_tool_belt
from scf_contracts import (
    CONTAINER_BACKED_KINDS,
    AgentObjective,
    CommandOutput,
    Policy,
    PolicySetup,
    RepoTarget,
    SandboxKind,
    SandboxNetwork,
    SandboxProvider,
    SandboxSession,
    SandboxSpec,
)
from scf_contracts.legacy_names import BRANCH_PREFIX, LEGACY_BRANCH_PREFIX, warn_once
from scf_policy.diff_gate import is_test_file
from scf_worker.deps_cache import DepsCache
from scf_worker.review_rules import policy_at, policy_ref, run_policy


@dataclass(frozen=True)
class RunWorkspace:
    path: Path
    branch: str
    tools: ToolRegistry
    #: The commit the run branch started from: a head equal to it means no commit (#214).
    base_commit: str = ""
    #: The tier the run's commands execute in, recorded on its ``agent_run`` row (#184).
    sandbox_kind: SandboxKind | None = None
    #: The checkout's repository, recorded when the worktree was made: git calls on the
    #: checkout name it, since the sandbox can rewrite the checkout's ``.git`` file.
    git_dir: Path | None = None
    #: The policy's ``setup``, when it declares one (#693).
    setup: CheckRun | None = None
    #: Each repository's own workspace, the primary's first, when the run has several (#381).
    repositories: tuple[tuple[RepoTarget, RunWorkspace], ...] = ()


#: Server-owned objective context: the pull request branch and pushed head a revision
#: continues from (#387).
REVISION_BRANCH_KEY = "revision_branch"

#: Server-owned objective context of a line's agent station: its tools and token cap (#327).
STATION_KEY = "station"


class ToolchainMissing(RuntimeError):
    """A declared command's program is not in the run's sandbox (#528).

    Found before any model call, so a run that could never run its own tests fails
    with ``reason`` (``toolchain_missing: <program>``) instead of spending turns
    on commands that exit 127.
    """

    def __init__(self, program: str) -> None:
        self.reason = f"toolchain_missing: {program}"
        super().__init__(self.reason)


_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
#: What ends one command of a list, pipeline or subshell: the next word starts another.
_SEPARATORS = {"&&", "||", ";", "|", "&", "(", ")"}


def command_programs(command: str) -> list[str]:
    """The programs ``command`` starts: the first word of each command in a list or
    pipeline (``cargo test && pnpm test``), after any ``NAME=value`` prefixes (#598)."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return []
    programs: list[str] = []
    expecting = True
    for word in words:
        if word in _SEPARATORS:
            expecting = True
        elif expecting and not _ASSIGNMENT.fullmatch(word) and not set(word) <= set("()<>|&;"):
            programs.append(word)
            expecting = False
    return programs


def command_program(command: str) -> str | None:
    """The program ``command`` starts: its first word after any ``NAME=value`` prefixes."""
    return next(iter(command_programs(command)), None)


def check_toolchains(policy: Policy | None, run_command: Callable[[str], CommandOutput]) -> None:
    """Raise :class:`ToolchainMissing` for the first program of a declared command that
    the sandbox cannot find, ``tests_command`` included (#562)."""
    commands = [*policy.commands.values(), policy.tests_command] if policy else []
    for command in filter(None, commands):
        for program in command_programs(command):
            if run_command(f"command -v {shlex.quote(program)}").exit_code != 0:
                raise ToolchainMissing(program)


#: Repository marker files and the sandbox language they select.
_LANGUAGE_MARKERS = (
    ("package.json", "node"),
    ("go.mod", "go"),
    ("Cargo.toml", "rust"),
    ("*.sln", "dotnet"),
    ("*.csproj", "dotnet"),
)


def detect_language(worktree: Path) -> str:
    """The sandbox language a repository's root files suggest: ``polyglot`` for markers
    of more than one toolchain (#598), ``python`` for none."""
    return sandbox_toolchain(
        language
        for pattern, language in _LANGUAGE_MARKERS
        if next(worktree.glob(pattern), None) is not None
    )


def branch_safe_key(key: str | None) -> str:
    """A tracker key as one branch-name component: letters, digits, ``_`` and ``-`` only.

    Git and the code hosts refuse spaces, ``~^:?*[\\``, ``..`` and more in a branch;
    ``ENG-7`` stays ``ENG-7`` (#379).
    """
    return re.sub(r"[^A-Za-z0-9_-]+", "-", key or "").strip("-")[:64]


def run_branch(prefix: str, run_id: uuid.UUID, key: str | None = None) -> str:
    """The branch :func:`prepared_workspace` creates for ``run_id``.

    A run from a tracker issue names the issue's ``key``, so the tracker's own
    integration links the branch and its pull request to the issue (#379). The
    ``/run-<id>`` suffix stays last: :func:`remove_run_worktrees` matches on it.
    """
    safe = branch_safe_key(key)
    return f"{prefix}/{safe + '/' if safe else ''}run-{run_id.hex[:12]}"


def existing_run_branch(repo: Path, run_id: uuid.UUID) -> str:
    """``run_id``'s branch in ``repo``: ``scf/run-<id>``, or ``forge/run-<id>`` when only
    that exists (a run started before the rename; read until 0.2.0)."""
    new, legacy = run_branch(BRANCH_PREFIX, run_id), run_branch(LEGACY_BRANCH_PREFIX, run_id)

    def exists(branch: str) -> bool:
        ref = f"refs/heads/{branch}"
        args = ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", ref]
        found = subprocess.run(  # nosec B603  # git with an argv list; no shell
            args, capture_output=True, timeout=_GIT_TIMEOUT
        )
        return found.returncode == 0

    if not exists(new) and exists(legacy):
        warn_once(f"{LEGACY_BRANCH_PREFIX}/run-<id>", f"{BRANCH_PREFIX}/run-<id>")
        return legacy
    return new


def run_worktree(mirror: Path, branch: str) -> Path | None:
    """The worktree of ``mirror`` checked out on ``branch``, if there is one."""
    for entry in _git_out(mirror, "worktree", "list", "--porcelain").split("\n\n"):
        fields = dict(line.partition(" ")[::2] for line in entry.splitlines())
        if fields.get("branch") == f"refs/heads/{branch}":
            return Path(fields["worktree"])
    return None


def ensure_run_worktree(mirror: Path, branch: str, base: str) -> Path:
    """A line run's one worktree, on ``branch``; made, from ``base`` if the branch is new.

    Removed when the run finishes or is cancelled; the holder's prefix is what that
    cleanup removes.
    """
    _git_out(mirror, "worktree", "prune")  # one whose directory a restart took away
    if (existing := run_worktree(mirror, branch)) is not None:
        return existing
    # Where every run's worktree goes: a container sandbox mounts it from there.
    root = SandboxSettings.from_env().worktree_root or None
    holder = Path(tempfile.mkdtemp(prefix="scf-wt-", dir=root))
    tree = holder / "tree"
    no_hooks = ("-c", "core.hooksPath=/dev/null")
    exists = not subprocess.run(  # nosec B603 B607  # git with an argv list; no shell
        ["git", *no_hooks, "-C", str(mirror), "rev-parse", "-q", "--verify", branch],
        capture_output=True,
    ).returncode
    args = [str(tree), branch] if exists else ["-b", branch, str(tree), base]
    try:
        _git_out(mirror, "worktree", "add", *args)
    except subprocess.CalledProcessError:
        shutil.rmtree(holder, ignore_errors=True)  # no empty holder left behind (#533)
        raise
    return tree


def station_belt(belt: ToolRegistry, allowed: Iterable[str], root: Path) -> ToolRegistry:
    """The tools of ``belt`` whose action is in ``allowed``.

    ``write_tests`` without ``write_code`` keeps the writing tools for test files only.
    """
    actions, kept = set(allowed), ToolRegistry()
    for name in belt.names():
        tool = belt.get(name)
        assert tool is not None  # named by the registry itself
        if tool.policy_action in actions:
            kept.register(tool)
        elif tool.policy_action == "write_code" and "write_tests" in actions:
            kept.register(replace(tool, action="write_tests", handler=_tests_only(tool, root)))
    return kept


def _tests_only(tool: Tool, root: Path) -> Callable[[dict[str, Any]], ToolResult]:
    def handler(args: dict[str, Any]) -> ToolResult:
        if "path" in args:  # git_commit names none
            path = (root / str(args["path"])).resolve()
            if not path.is_relative_to(root.resolve()) or not is_test_file(
                path.relative_to(root.resolve()).as_posix()
            ):
                return ToolResult(ok=False, error=f"not a test file: {args['path']}")
        return tool.run(args)

    return handler


def remove_run_worktrees(
    repos: Iterable[Path], run_ids: Iterable[uuid.UUID], *, deadline: float | None = None
) -> list[Path]:
    """Remove the worktrees left in ``repos`` on these runs' branches; return what was removed.

    Idempotent: a run with no worktree left is a no-op. The run branches stay, as
    after a normal run. Past ``deadline`` (``time.monotonic()``) it raises
    ``TimeoutError`` instead of starting another git call.
    """

    def git(repo: Path, *args: str) -> str:
        timeout = _GIT_TIMEOUT
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                raise TimeoutError("worktree cleanup ran out of time")
        return _git_out(repo, *args, timeout=timeout)

    suffixes = tuple(run_branch("", run_id) for run_id in run_ids)
    removed: list[Path] = []
    if not suffixes:
        return removed
    for repo in repos:
        listing = git(repo, "worktree", "list", "--porcelain")
        for entry in listing.split("\n\n"):
            fields = dict(line.partition(" ")[::2] for line in entry.splitlines())
            if fields.get("branch", "").endswith(suffixes):
                path = Path(fields["worktree"])
                # Not `git worktree remove`: it refuses a checkout with a repository of its own.
                if path.exists():
                    shutil.rmtree(path)
                # WorktreeSandbox's temp holder; forge-wt- is its name before the rename.
                if path.parent.name.startswith(("scf-wt-", "forge-wt-")):
                    shutil.rmtree(path.parent, ignore_errors=True)
                removed.append(path)
        git(repo, "worktree", "prune")
    return removed


_GIT_TIMEOUT = 60.0


def _git_out(repo: Path, *args: str, timeout: float = _GIT_TIMEOUT) -> str:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout,
    ).stdout


def file_at(repo: Path, ref: str, path: str) -> str:
    """``path`` as committed at ``ref``, or nothing when it is not there."""
    try:
        return _git_out(repo, "show", f"{ref}:{path}")
    except subprocess.CalledProcessError:
        return ""


def instructions_at(repo: Path, ref: str) -> str:
    """The repository's root instructions as committed at ``ref`` (#640), or nothing."""
    for name in INSTRUCTION_FILENAMES:
        if text := file_at(repo, ref, name):
            return text[:AGENTS_MD_MAX_BYTES]
    return ""


def _repo_policy(worktree: Path) -> Policy | None:
    try:
        return run_policy(worktree)
    except FileNotFoundError:
        return None


@contextmanager
def prepared_workspace(
    objective: AgentObjective,
    *,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    settings: SandboxSettings | None = None,
    model: str | Callable[[], str | None] | None = None,
    sandbox_id: uuid.UUID | None = None,
) -> Iterator[RunWorkspace | None]:
    """Yield a ready workspace, or ``None`` when the objective names no repository.

    ``model`` is the model the run uses, named in each commit's ``Assisted-by:`` (#214).
    ``sandbox_id`` names the sandbox when it is not the run's only one (#381).
    """
    repo_path = objective.context.get("repo_path")
    if not repo_path:
        yield None
        return
    target = objective.primary_repo_target
    base_branch = target.base_branch if target else "main"
    prefix = (target.branch_prefix if target else None) or BRANCH_PREFIX
    # Only a run from a tracker issue carries the server-set ``source`` (ADR-0014).
    fresh = run_branch(prefix, run_id, objective.key if objective.context.get("source") else None)
    branch = fresh
    # A revision (#387) works on its pull request's branch, from the head last pushed.
    revision = objective.context.get(REVISION_BRANCH_KEY)
    if isinstance(revision, dict) and revision.get("branch") and revision.get("head"):
        base_branch, branch = str(revision["head"]), str(revision["branch"])
    settings = settings or SandboxSettings.from_env()
    station = objective.context.get(STATION_KEY)
    worktree_sandbox: WorktreeSandbox | None = None
    if isinstance(station, dict):
        # A line's stations share one worktree, which the run's cleanup removes (#327).
        repo = Path(str(repo_path))
        branch = existing_run_branch(repo, uuid.UUID(str(objective.context["workflow_run_id"])))
        worktree = ensure_run_worktree(repo, branch, base_branch)
        git_dir = worktree_git_dir(repo, worktree)
        shutil.rmtree(worktree.parent / "deps", ignore_errors=True)  # the last station's setup
    else:
        worktree_sandbox = WorktreeSandbox(
            repo_path,
            base_branch=base_branch,
            branch_prefix=prefix,
            root=settings.worktree_root or None,
        )
        worktree = worktree_sandbox.create(branch=branch, reset=branch != fresh)
        assert worktree_sandbox.git_dir is not None  # set by create()
        git_dir = worktree_sandbox.git_dir
    try:
        base_commit = _git(worktree, "rev-parse", "HEAD", git_dir=git_dir).stdout.strip()
        # From the base branch at the pinned commit, as every later reader (#681): never the
        # worktree, which for a revision is the agent's own branch.
        policy = policy_at(Path(str(repo_path)), policy_ref(objective))
        with _sandbox_commands(
            worktree,
            policy,
            repo=Path(str(repo_path)),
            base=target.base_branch if target else base_branch,
            run_id=sandbox_id or run_id,
            workspace_id=workspace_id,
            settings=settings,
            keep_deps=branch == fresh,  # no agent has changed this checkout yet
        ) as (sandbox_kind, run_command, setup):
            check_toolchains(policy, run_command)  # before any model call (#528)
            tools = agent_tool_belt(
                worktree,
                run_id=str(run_id),
                model=model,
                commands=policy.commands if policy else None,
                tests_command=policy.tests_command if policy else None,
                run_command=run_command,
                git_dir=git_dir,
                identity=policy.commit_identity if policy else None,
            )
            if isinstance(station, dict):
                tools = station_belt(tools, station["tools"], worktree)
            yield RunWorkspace(
                path=worktree,
                branch=branch,
                tools=tools,
                base_commit=base_commit,
                sandbox_kind=sandbox_kind,
                git_dir=git_dir,
                setup=setup,
            )
    finally:
        if worktree_sandbox is not None:
            worktree_sandbox.cleanup()


def _volume_subpath(worktree: Path, settings: SandboxSettings) -> str:
    """``worktree`` within the worktree volume: the one directory a container sandbox mounts."""
    root = settings.worktree_root
    if not root:
        raise SandboxStartupError(
            "SCF_SANDBOX_WORKTREE_ROOT is unset: a container sandbox mounts one run's "
            "checkout from the worktree volume, so set it to where the worker mounts that volume"
        )
    try:
        subpath = worktree.resolve().relative_to(Path(root).resolve())
    except ValueError:
        subpath = Path()
    if subpath == Path():
        raise SandboxStartupError(
            f"the checkout {worktree} is not a directory under SCF_SANDBOX_WORKTREE_ROOT "
            f"({root}), so a container sandbox cannot mount it alone"
        )
    return (Path(settings.worktree_subpath) / subpath).as_posix()


def resolve_sandbox(
    worktree: Path,
    policy: Policy | None,
    *,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    settings: SandboxSettings | None = None,
    network: SandboxNetwork | None = None,
) -> tuple[SandboxSpec, SandboxProvider]:
    """The sandbox over ``worktree``: workspace settings strengthened by ``policy``."""
    resolved_settings = settings or SandboxSettings.from_env()
    spec = resolve_sandbox_settings(
        resolved_settings,
        policy.sandbox if policy else None,
        language=(
            sandbox_toolchain(policy.languages)
            if policy and policy.languages
            else detect_language(worktree)
        ),
        agent_run_id=run_id,
        workspace_id=workspace_id,
        host_worktree_path=str(worktree),
    )
    if network is not None:  # the caller's posture wins over the policy's (checks: none)
        spec = spec.model_copy(update={"network": network})
    if spec.kind in CONTAINER_BACKED_KINDS:
        subpath = _volume_subpath(worktree, resolved_settings)
        spec = spec.model_copy(update={"worktree_subpath": subpath})
        # The sandbox runs as another uid; open only this checkout to it. Its holder
        # directory stays private to the worker (mkdtemp makes it 0700).
        subprocess.run(  # nosec B603 B607  # fixed argv, no shell
            ["chmod", "-R", "a+rwX", str(worktree)], check=True, capture_output=True
        )
    provider = build_sandbox_provider(resolved_settings.model_copy(update={"kind": spec.kind}))
    # The provider union widens ``create``'s result; every provider is a SandboxProvider.
    return spec, cast(SandboxProvider, provider)


@contextmanager
def _sandbox_commands(
    worktree: Path,
    policy: Policy | None,
    *,
    repo: Path | None,
    base: str | None = None,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    settings: SandboxSettings | None,
    network: SandboxNetwork | None = None,
    timeout_s: int | None = None,
    keep_deps: bool = False,
) -> Iterator[tuple[SandboxKind, Callable[[str], CommandOutput], CheckRun | None]]:
    """One sandbox session over ``worktree`` for the whole block: its tier, a command runner
    and the policy's ``setup``, which ran before it (#693).

    The sandbox is the workspace settings strengthened by ``policy`` (never weakened).
    ``repo`` and ``base`` are those of :func:`prepared_sandbox`.
    ``timeout_s`` lowers the per-command limit further, never raises it.
    """
    spec, provider, setup = prepared_sandbox(
        worktree,
        policy,
        repo=repo,
        base=base,
        run_id=run_id,
        workspace_id=workspace_id,
        settings=settings,
        network=network,
        keep_deps=keep_deps,
    )
    exec_timeout = min(spec.exec_timeout_seconds, timeout_s or spec.exec_timeout_seconds)
    with _session(spec, provider, exec_timeout) as run_command:
        yield spec.kind, run_command, setup


#: The check id a policy's ``setup`` is reported under (#693).
SETUP_CHECK = "dependency_setup"


class SetupFailed(SandboxError):
    """The policy's ``setup`` did not exit 0 in its time, so nothing ran after it (#693)."""

    def __init__(self, run: CheckRun) -> None:
        self.run = run
        self.reason = (
            f"setup_timed_out: the policy's setup was stopped after {run.duration_ms // 1000} s"
            if run.timed_out
            else f"setup_failed: the policy's setup command exited {run.exit_code}"
        )
        super().__init__(self.reason)


def prepared_sandbox(
    worktree: Path,
    policy: Policy | None,
    *,
    repo: Path | None,
    base: str | None = None,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    settings: SandboxSettings | None = None,
    network: SandboxNetwork | None = None,
    keep_deps: bool = False,
) -> tuple[SandboxSpec, SandboxProvider, CheckRun | None]:
    """:func:`resolve_sandbox`, after running the policy's ``setup`` over ``worktree`` (#693).

    ``worktree`` is a worktree of ``repo``, or no checkout when that is ``None``. It gets a
    repository of its own with its commit and ``base`` (:func:`own_repository`), so git works
    in the sandbox; the worker's git calls keep naming ``repo``'s.

    The setup's sandbox is removed before this returns; the returned one mounts what it
    left, the checkout and its package caches. The caches start from an earlier setup's, when
    ``worktree``'s commit may read one; ``keep_deps`` keeps them for later ones.
    Raises :class:`SetupFailed`.
    """
    settings = settings or SandboxSettings.from_env()
    git_dir = worktree_git_dir(repo, worktree) if repo else None
    if git_dir is not None:
        own_repository(worktree, git_dir, base)
    spec, provider = resolve_sandbox(
        worktree,
        policy,
        run_id=run_id,
        workspace_id=workspace_id,
        settings=settings,
        network=network,
    )
    if policy is None or policy.setup is None:
        return spec, provider, None
    if settings.backend == "kubernetes":
        raise SandboxStartupError(
            "the policy's setup does not run on SCF_SANDBOX_BACKEND=kubernetes: put the "
            "dependencies in a sandbox image on SCF_SANDBOX_ALLOWED_IMAGES, name it in the "
            "policy's `sandbox: {image: ...}` and remove `setup`, or run this "
            "repository on a worker with the docker backend"
        )
    if spec.kind not in CONTAINER_BACKED_KINDS:
        raise SandboxStartupError(
            "the policy's setup needs a Docker container sandbox, which alone can limit it to "
            "its registries: set `sandbox: {isolation: container}` in the policy"
        )
    cache = (
        DepsCache.of(
            git_dir,
            policy.setup,
            root=settings.worktree_root,
            workspace_id=workspace_id,
            image=spec.image,
        )
        if git_dir
        else None
    )
    deps = worktree.parent / "deps"  # in the checkout's own holder, removed with it
    cached = cache.restore(deps) if cache else None
    if cached is None:
        deps.mkdir()
    deps.chmod(0o777)  # nosec B103  # the sandbox is another uid; the holder is 0700
    spec = spec.model_copy(
        update={"deps_subpath": _volume_subpath(deps, settings)},
    )
    run = _run_setup(spec, policy.setup, settings)
    if not run.passed:
        raise SetupFailed(run)
    if cached:
        run = replace(run, output_tail=f"Package caches from {cached}\n{run.output_tail}")
    elif cache and keep_deps:
        cache.save(deps)
    return spec, provider, run


_COPY_COREPACK = "! test -d /usr/local/share/corepack || cp -R /usr/local/share/corepack /deps/"


def _run_setup(spec: SandboxSpec, setup: PolicySetup, settings: SandboxSettings) -> CheckRun:
    """Run ``setup.command`` in its own sandbox, which reaches ``setup.registries`` alone."""
    provider = build_sandbox_provider(
        _check_settings(settings).model_copy(update={"kind": spec.kind})
    )
    spec = spec.model_copy(
        update={
            "network": SandboxNetwork.EGRESS if setup.registries else SandboxNetwork.NONE,
            "registries": list(dict.fromkeys(setup.registries)),
            "setup_commands": [],
            "read_only_workspace": False,  # it installs into the checkout, also a report's
            # For the package manager version the repository pins; off in the images.
            "env": {**spec.env, "COREPACK_ENABLE_NETWORK": "1"},
        }
    )
    with _session(
        spec, cast(SandboxProvider, provider), setup.timeout_seconds, must_end=True
    ) as run_command:
        try:
            # The package manager the image ships, where the sandbox can add another version.
            copied = _check_run(run_command, SETUP_CHECK, _COPY_COREPACK)
            if not copied.passed:
                return copied
            return _check_run(run_command, SETUP_CHECK, setup.command)
        finally:
            with suppress(SandboxError):  # so the worker, another uid, can remove it all
                run_command("chmod -R a+rwX /deps /workspace 2>/dev/null || true")


@contextmanager
def _session(
    spec: SandboxSpec, provider: SandboxProvider, timeout_s: int, *, must_end: bool = False
) -> Iterator[Callable[[str], CommandOutput]]:
    """A command runner in one sandbox session, each command limited to ``timeout_s``.

    With ``must_end``, a sandbox that cannot be removed afterwards raises ``SandboxError``:
    the caller gives its checkout to another one.
    """
    loop = asyncio.new_event_loop()
    session: SandboxSession | None = None
    try:
        loop.run_until_complete(provider.preflight())
        live_session = loop.run_until_complete(provider.create(spec))
        session = live_session

        def run_command(command: str) -> CommandOutput:
            limit = timeout_s
            if (deadline := activity_deadline()) is not None:  # end in time to be recorded
                left = (deadline - datetime.now(UTC)).total_seconds() - _RECORD_SECONDS
                limit = max(1, min(limit, int(left)))
            return loop.run_until_complete(
                live_session.run(command, cwd=live_session.workspace_dir, timeout_s=limit)
            )

        yield run_command
    finally:
        if session is not None:
            with suppress(SandboxError):
                loop.run_until_complete(session.teardown(reason="run_complete"))
        loop.close()
    if must_end and not getattr(session, "removed", False):
        raise SandboxError("the setup's sandbox could not be removed")


#: What a workflow activity keeps of its time to record what its last command did (#693).
_RECORD_SECONDS = 60


def activity_deadline() -> datetime | None:
    """When the workflow activity running this times out, or ``None`` outside one (#402)."""
    if not activity.in_activity():
        return None
    info = activity.info()
    timeout = info.start_to_close_timeout
    return info.started_time + timeout if timeout else None


#: The result a repository that declares no command gets: a failure named for its
#: reason (spec 001, verification scenario 3), never an empty pass.
NO_DECLARED_CHECKS = {"no_checks_declared": False}

#: The most output a recorded check keeps: the last lines of each stream (#172).
CHECK_OUTPUT_TAIL_LINES = 400


@dataclass(frozen=True)
class CheckRun:
    """One declared command's run on the checked commit.

    A declared command that failed is rerun (#402): ``attempts`` holds every run, first
    to last, and the check's own fields are its last failure, the output a builder can
    act on. Every other check runs once and has no ``attempts``.
    """

    id: str
    exit_code: int
    timed_out: bool
    started_at: datetime
    duration_ms: int
    output_tail: str
    attempts: tuple[CheckRun, ...] = ()
    #: The policy's ``allow_flaky_pass``: whether a flaky check counts as passed.
    allow_flaky_pass: bool = False

    @property
    def flaky(self) -> bool:
        """Failed, then passed on a rerun of the same commit (#402)."""
        return len(self.attempts) > 1 and self.attempts[-1].passed

    @property
    def passed(self) -> bool:
        return (self.exit_code == 0 and not self.timed_out) or (
            self.flaky and self.allow_flaky_pass
        )

    @property
    def outcome(self) -> str:
        """``flaky``, ``passed`` or ``failed``: flaky whether or not it counts as passed."""
        return "flaky" if self.flaky else "passed" if self.passed else "failed"


@contextmanager
def detached_worktree(repo_path: Path, commit: str, *, root: str | None = None) -> Iterator[Path]:
    """A fresh, detached worktree of ``commit``, removed afterwards (#172, #173).

    It holds only the commit: nothing from the agent's session. It is made under
    ``root`` (default ``SCF_SANDBOX_WORKTREE_ROOT``), where a container sandbox can mount it.
    """
    root = SandboxSettings.from_env().worktree_root if root is None else root
    holder = Path(tempfile.mkdtemp(prefix="scf-checkout-", dir=root or None))
    worktree = holder / "tree"
    try:
        _git_out(repo_path, "worktree", "add", "--detach", str(worktree), commit)
        yield worktree
    finally:
        shutil.rmtree(holder, ignore_errors=True)
        with suppress(subprocess.SubprocessError):
            _git_out(repo_path, "worktree", "prune")


def _tail(*streams: str) -> str:
    """The last lines of each stream, so a noisy stderr cannot push out stdout's verdict."""
    tails = ("\n".join(s.splitlines()[-CHECK_OUTPUT_TAIL_LINES:]) for s in streams if s)
    return "\n".join(tails)


def run_declared_checks(
    repo_path: Path,
    commit: str,
    policy: Policy | None,
    *,
    base: str | None = None,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    settings: SandboxSettings | None = None,
    deadline: datetime | None = None,
) -> list[CheckRun]:
    """Run ``policy.commands`` in a sandbox on a fresh, detached worktree of ``commit``.

    One run per command, passing when it exited 0 within its time limit. A command
    that failed runs again in the same worktree and sandbox, up to
    ``policy.flaky_reruns`` times, until it passes (#402); a rerun that would not end
    by ``deadline`` (judged by the last run's duration) is not started. The sandbox
    is asked for no network, whatever the policy asks for; the container tiers
    enforce that, the worktree tier cannot (it is not a sandbox, #184). The worktree
    holds only the commit (nothing from the agent's session) and is removed
    afterwards, so running again checks the same commit afresh. Its own repository also
    holds ``base``, the run's base branch. No declared command
    returns no runs. The policy's ``setup`` comes first, as :data:`SETUP_CHECK`: one that
    fails is the only run returned (#693).
    """
    commands = policy.commands if policy else {}
    if not commands:
        return []
    settings = settings or SandboxSettings.from_env()
    try:
        with (
            detached_worktree(repo_path, commit, root=settings.worktree_root) as worktree,
            _sandbox_commands(
                worktree,
                policy,
                repo=repo_path,
                base=base,
                run_id=run_id,
                workspace_id=workspace_id,
                settings=_check_settings(settings),
                network=SandboxNetwork.NONE,
            ) as (_, run_command, setup),
        ):
            assert policy is not None  # it declared the commands

            def fits(last: CheckRun) -> bool:
                if deadline is None:
                    return True
                return datetime.now(UTC) + timedelta(milliseconds=last.duration_ms) < deadline

            runs: list[CheckRun] = [setup] if setup else []
            for name, command in commands.items():
                tries = [_check_run(run_command, name, command)]
                while (
                    not tries[-1].passed and len(tries) <= policy.flaky_reruns and fits(tries[-1])
                ):
                    tries.append(_check_run(run_command, name, command))
                failures = [t for t in tries if not t.passed]
                shown = failures[-1] if failures else tries[0]
                runs.append(
                    replace(shown, attempts=tuple(tries), allow_flaky_pass=policy.allow_flaky_pass)
                )
            return runs
    except SetupFailed as failed:
        return [failed.run]


def _check_settings(settings: SandboxSettings | None) -> SandboxSettings:
    # A check's verdict comes last, and the sandbox keeps only the start of an
    # output over its cap; the whole output is in memory already, so keep it all.
    return (settings or SandboxSettings.from_env()).model_copy(
        update={"output_cap_bytes": sys.maxsize}
    )


def _check_run(run_command: Callable[[str], CommandOutput], name: str, command: str) -> CheckRun:
    started_at = datetime.now(UTC)
    output = run_command(command)
    return CheckRun(
        id=name,
        exit_code=output.exit_code,
        timed_out=output.timed_out,
        started_at=started_at,
        duration_ms=output.duration_ms,
        output_tail=_tail(output.stdout, output.stderr),
    )


#: The check id a declared end-to-end check is reported under (#404).
E2E_CHECK = "e2e"
#: What a check attempt records under ``e2e`` when that check did not run: never a pass.
E2E_NONE_DECLARED = "none_declared"
E2E_NOT_REQUIRED = "not_required"


def e2e_not_run_reason(repo_path: Path, base: str, head: str, policy: Policy | None) -> str | None:
    """Why the end-to-end check need not run on ``base...head``, or ``None`` when it must.

    It must when the change adds, changes or removes a file matching ``e2e.paths``.
    """
    if policy is None or policy.e2e is None:
        return E2E_NONE_DECLARED
    changed = _git_out(repo_path, "diff", "--name-only", "-z", "--no-renames", f"{base}...{head}")
    touched = any(
        PurePosixPath(path).full_match(glob)
        for path in filter(None, changed.split("\0"))
        for glob in policy.e2e.paths
    )
    return None if touched else E2E_NOT_REQUIRED


def run_e2e_check(
    repo_path: Path,
    commit: str,
    policy: Policy,
    *,
    base: str | None = None,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    settings: SandboxSettings | None = None,
) -> CheckRun:
    """Run ``policy.e2e.command`` as the check ``e2e`` on a fresh worktree of ``commit``.

    The sandbox is asked for no network: a container tier keeps loopback, so the
    command can start the app and reach it on a local port, but nothing outside
    (#404). The worktree tier cannot enforce that (#184). ``e2e.timeout_seconds``
    lowers the sandbox's per-command limit, never raises it.
    """
    assert policy.e2e is not None  # the caller asked e2e_not_run_reason first
    settings = settings or SandboxSettings.from_env()
    try:
        with (
            detached_worktree(repo_path, commit, root=settings.worktree_root) as worktree,
            _sandbox_commands(
                worktree,
                policy,
                repo=repo_path,
                base=base,
                run_id=run_id,
                workspace_id=workspace_id,
                settings=_check_settings(settings),
                network=SandboxNetwork.NONE,
                timeout_s=policy.e2e.timeout_seconds,
            ) as (_, run_command, _),
        ):
            return _check_run(run_command, E2E_CHECK, policy.e2e.command)
    except SetupFailed as failed:
        return replace(failed.run, id=E2E_CHECK)


__all__ = [
    "CHECK_OUTPUT_TAIL_LINES",
    "E2E_CHECK",
    "E2E_NONE_DECLARED",
    "E2E_NOT_REQUIRED",
    "NO_DECLARED_CHECKS",
    "REVISION_BRANCH_KEY",
    "SETUP_CHECK",
    "CheckRun",
    "RunWorkspace",
    "SetupFailed",
    "ToolchainMissing",
    "activity_deadline",
    "check_toolchains",
    "command_program",
    "command_programs",
    "detached_worktree",
    "detect_language",
    "e2e_not_run_reason",
    "existing_run_branch",
    "file_at",
    "instructions_at",
    "prepared_sandbox",
    "prepared_workspace",
    "remove_run_worktrees",
    "resolve_sandbox",
    "run_branch",
    "run_declared_checks",
    "run_e2e_check",
]
