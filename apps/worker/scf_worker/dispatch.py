"""Dispatcher: board task -> agent objective, over a fresh repository mirror (spec G §4a).

``ensure_mirror`` keeps one bare clone per connected repository under
``SCF_REPO_MIRRORS_DIR/<owner>/<name>`` and fetches it before a run with an
installation token scoped to that repository and ``contents:read`` only, passed
to git through environment configuration (never argv). ``objective_for_task``
maps a ``task`` row onto the objective the worker runs; runs never share a
worktree, only the mirror's object store.
"""

from __future__ import annotations

import os
import re
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from scf_contracts import AgentObjective, CodeHost
from scf_contracts.env import getenv
from scf_contracts.legacy_names import BRANCH_PREFIX, LEGACY_BRANCH_PREFIX, warn_once
from scf_db.models import Task
from scf_integrations.code_hosts import CodeHostUnsupported, GitHubAppCredentials
from scf_integrations.code_hosts.github import git_env as github_git_env
from scf_worker.code_hosts import run_code_host
from scf_worker.finalizer import github_code_host

#: The only permission a mirror-fetch token carries.
MIRROR_TOKEN_PERMISSIONS: dict[str, str] = {"contents": "read"}
#: Run branches are never fetched back: they are made here and only pushed. A line run
#: keeps its branch checked out in a worktree of the mirror, and git refuses a fetch
#: into a checked-out branch, so fetching them would fail every fetch of the repository
#: (#181). A negative refspec needs git 2.29 or later.
RUN_BRANCHES_UNFETCHED = (
    f"^refs/heads/{BRANCH_PREFIX}/run-*",
    f"^refs/heads/{LEGACY_BRANCH_PREFIX}/run-*",  # made before the rename, until 0.2.0
)

TokenMinter = Callable[[str], str]


DEFAULT_MIRRORS_DIR = Path("/var/lib/scf/mirrors")
#: The default before the rename, still used while only it exists (until 0.2.0).
LEGACY_MIRRORS_DIR = Path("/var/lib/forge/mirrors")


def mirrors_dir() -> Path:
    if configured := getenv("SCF_REPO_MIRRORS_DIR"):
        return Path(configured)
    if not DEFAULT_MIRRORS_DIR.exists() and LEGACY_MIRRORS_DIR.is_dir():
        warn_once(str(LEGACY_MIRRORS_DIR), str(DEFAULT_MIRRORS_DIR))
        return LEGACY_MIRRORS_DIR
    return DEFAULT_MIRRORS_DIR


_REPO_PART = re.compile(r"[A-Za-z0-9_.-]{1,100}")


def split_repo_name(repo_full_name: str) -> tuple[str, str]:
    """``owner/name`` with GitHub's character set; anything path-like is refused."""
    owner, sep, name = repo_full_name.partition("/")
    for part in (owner, name):
        if not sep or not _REPO_PART.fullmatch(part) or part in {".", ".."}:
            raise ValueError(f"repo must be 'owner/name', got {repo_full_name!r}")
    return owner, name


def workspace_mirrors(workspace_id: uuid.UUID) -> Path:
    """Mirrors are namespaced per workspace, so a run can only ever reach its own tenant's."""
    return mirrors_dir() / str(workspace_id)


class RepositoryUnavailable(RuntimeError):
    """The run names a repository the worker cannot provide."""


def resolve_run_repository(
    objective: AgentObjective,
    *,
    credentials: GitHubAppCredentials | None = None,
    minter: Callable[[GitHubAppCredentials], TokenMinter] | None = None,
) -> AgentObjective:
    """Point ``context["repo_path"]`` at the workspace's mirror of ``repo_full_name``.

    ``repo_full_name`` and ``workspace_id`` are server-owned context keys (the API strips
    callers' values and checks the repository is connected to the workspace). The path is
    always derived here, never taken from the caller. With the workspace's credentials for
    the repository's code host (#186, #375) the mirror is cloned or fetched with a
    read-only one-repo token; without them an existing mirror is used as is, and a
    missing one refuses. A provider with no code host refuses.
    """
    context = objective.context
    full_name = context.get("repo_full_name")
    if not full_name:
        return objective
    workspace_id = uuid.UUID(str(context["workspace_id"]))
    try:
        owner, name = split_repo_name(str(full_name))
    except ValueError as exc:
        raise RepositoryUnavailable(str(exc)) from exc
    root = workspace_mirrors(workspace_id)
    path = root / owner / name
    run = context.get("agent_run_id") or context.get("workflow_run_id")
    run_id = uuid.UUID(str(run)) if run else None
    try:
        host: CodeHost | None = (
            github_code_host(credentials, workspace_id=workspace_id, run_id=run_id)
            if credentials
            else run_code_host(workspace_id, f"{owner}/{name}", run_id=run_id)
        )
    except CodeHostUnsupported as exc:
        raise RepositoryUnavailable(str(exc)) from exc
    if host is not None:
        token = (
            minter(credentials)(name)
            if minter and credentials
            else host.token(f"{owner}/{name}", MIRROR_TOKEN_PERMISSIONS)
        )
        path = ensure_mirror(
            str(full_name),
            root=root,
            remote_url=host.git_remote(f"{owner}/{name}"),
            token=token,
            git_env=host.git_env,
        )
    elif not (path / "HEAD").is_file():
        raise RepositoryUnavailable(
            f"no mirror of {full_name} for this workspace and no GitHub App credentials to fetch it"
        )
    return objective.model_copy(update={"context": {**context, "repo_path": str(path)}})


def _git_env(token: str | None, git_env: Callable[[str], dict[str, str]]) -> dict[str, str]:
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(git_env(token) if token else {})}


def ensure_mirror(
    repo_full_name: str,
    *,
    root: Path,
    remote_url: str,
    token: str | None = None,
    git_env: Callable[[str], dict[str, str]] = github_git_env,
) -> Path:
    """Bare-clone ``repo_full_name`` under ``root`` if absent, else fetch every branch.

    Bare, so fetching never collides with a checked-out branch; worktrees are
    added from it per run. No ``--prune``: run branches that were never pushed
    live only here and must not be deleted by a fetch. ``git_env`` gives git the
    token for the code host; a direct caller without a host fetches from GitHub.
    """
    owner, name = split_repo_name(repo_full_name)
    path = root / owner / name
    git = ["git", "-c", "core.hooksPath=/dev/null"]
    if not (path / "HEAD").is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [*git, "clone", "--bare", "--quiet", remote_url, str(path)],
            env=_git_env(token, git_env),
            check=True,
            capture_output=True,
        )
    else:
        subprocess.run(
            [
                *git,
                "fetch",
                "--quiet",
                remote_url,
                "+refs/heads/*:refs/heads/*",
                *RUN_BRANCHES_UNFETCHED,
            ],
            cwd=path,
            env=_git_env(token, git_env),
            check=True,
            capture_output=True,
        )
    return path


def objective_for_task(
    task: Task,
    *,
    agent_run_id: uuid.UUID,
    repo_full_name: str | None,
    repo_path: Path | None = None,
) -> AgentObjective:
    """The objective for one board task, acting on ``repo_path`` when given.

    Without ``repo_path`` the run resolves it from ``repo_full_name`` through
    :func:`resolve_run_repository`.
    """
    context: dict[str, Any] = {
        "workspace_id": str(task.workspace_id),
        "agent_run_id": str(agent_run_id),
    }
    if repo_full_name:
        context["repo_full_name"] = repo_full_name
    if repo_path is not None:
        context["repo_path"] = str(repo_path)
    raw: dict[str, Any] = {
        "task_id": task.id,
        "key": task.key,
        "objective": task.title,
        "description": task.description,
        "execution_mode": task.execution_mode.value,
        "repo_targets": task.repo_targets,
        "acceptance_criteria": task.acceptance_criteria,
        "allowed_actions": task.allowed_actions,
        "restricted_actions": task.restricted_actions,
        "context": context,
    }
    return AgentObjective.model_validate(raw)


__all__ = [
    "MIRROR_TOKEN_PERMISSIONS",
    "RepositoryUnavailable",
    "ensure_mirror",
    "mirrors_dir",
    "objective_for_task",
    "resolve_run_repository",
    "split_repo_name",
    "workspace_mirrors",
]
