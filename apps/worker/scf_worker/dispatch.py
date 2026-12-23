"""Dispatcher: board task -> agent objective, over a fresh repository mirror (spec G §4a).

``ensure_mirror`` keeps one bare clone per connected repository under
``SCF_REPO_MIRRORS_DIR/<owner>/<name>`` and fetches it before a run with an
installation token scoped to that repository and ``contents:read`` only, passed
to git through environment configuration (never argv). ``objective_for_task``
maps a ``task`` row onto the objective the worker runs; runs never share a
worktree, only the mirror's object store.
"""

from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import re
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from scf_auth.redaction import REDACTED, SecretRedactor
from scf_contracts import AgentObjective, CodeHost
from scf_contracts.env import getenv
from scf_contracts.legacy_names import warn_once
from scf_db.models import Task
from scf_integrations.code_hosts import CodeHostUnsupported, GitHubAppCredentials
from scf_integrations.code_hosts.github import git_env as github_git_env
from scf_worker.code_hosts import run_code_host
from scf_worker.finalizer import github_code_host

#: The only permission a mirror-fetch token carries.
MIRROR_TOKEN_PERMISSIONS: dict[str, str] = {"contents": "read"}
#: A run branch: ``run_branch`` ends each in ``/run-<12 hex>``, whatever its prefix.
RUN_BRANCH = re.compile(r"/run-[0-9a-f]{12}$")

TokenMinter = Callable[[str], str]

logger = logging.getLogger(__name__)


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
    if objective.local_root is not None:
        return _snapshot_local_root(objective)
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
            f"no mirror of {full_name} for this workspace and no GitHub App credentials "
            "or GitLab token to fetch it"
        )
    return objective.model_copy(update={"context": {**context, "repo_path": str(path)}})


#: Under a workspace's mirrors, where no ``owner/name`` mirror can be: GitHub owners
#: have no underscore.
LOCAL_SNAPSHOTS = "_local"


def _snapshot_local_root(objective: AgentObjective) -> AgentObjective:
    """Point a report run at a commit of its local checkout's files as they are now (#649).

    The checkout is resolved inside the workspace's sync directory, as a knowledge sync
    resolves its root, and is only read: git writes the snapshot's index and objects to
    a repository under the workspace's mirrors, so the run then reads it as any mirror,
    through a read-only, detached worktree. Files the checkout's ``.gitignore`` names
    are left out; a nested repository is kept as a link to its commit, without its files.
    """
    from scf_knowledge.sync import resolve_sync_root
    from scf_worker.review_rules import POLICY_COMMIT_KEY
    from scf_worker.syncer import knowledge_sync_root

    context = objective.context
    workspace_id = uuid.UUID(str(context["workspace_id"]))
    sync_root = knowledge_sync_root()
    if not sync_root:
        raise RepositoryUnavailable("the worker has no sync directory (SCF_KNOWLEDGE_SYNC_ROOT)")
    try:
        checkout = resolve_sync_root(sync_root, workspace_id, str(objective.local_root))
    except ValueError as exc:  # outside the directory, or a NUL byte
        raise RepositoryUnavailable(str(exc)) from exc
    if not os.path.isdir(checkout):
        raise RepositoryUnavailable("local_root is missing or not a directory")
    key = hashlib.sha256(checkout.encode()).hexdigest()[:32]
    snapshots = workspace_mirrors(workspace_id) / LOCAL_SNAPSHOTS / key
    with tempfile.TemporaryDirectory() as tmp:
        env = {
            **os.environ,
            "GIT_DIR": str(snapshots),
            "GIT_WORK_TREE": checkout,
            # A fresh index per run: two runs on one checkout never share a lock.
            "GIT_INDEX_FILE": str(Path(tmp) / "index"),
            "GIT_AUTHOR_NAME": "scf",
            "GIT_AUTHOR_EMAIL": "scf@localhost",
            "GIT_COMMITTER_NAME": "scf",
            "GIT_COMMITTER_EMAIL": "scf@localhost",
        }

        def git(*args: str, env: dict[str, str] = env) -> str:
            # The checkout may belong to another user; it is only read.
            argv = ["git", "-c", f"safe.directory={checkout}", *args]
            try:
                return subprocess.run(  # nosec B603  # git with an argv list; no shell
                    argv, env=env, check=True, capture_output=True, text=True, timeout=600
                ).stdout.strip()
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                reason = f"could not read local_root: git {args[0]} failed"
                raise RepositoryUnavailable(reason) from exc

        if not (snapshots / "HEAD").is_file():
            snapshots.parent.mkdir(parents=True, exist_ok=True)
            git("init", "--quiet", "--bare", str(snapshots), env=dict(os.environ))
        git("add", "--all")
        # shortcut: no ref keeps the commit; git's two-week prune grace outlasts any run.
        commit = git("commit-tree", git("write-tree"), "-m", f"local_root {objective.local_root}")
    update = {"repo_path": str(snapshots), POLICY_COMMIT_KEY: commit}
    return objective.model_copy(update={"context": {**context, **update}})


def run_mirror(workspace_id: uuid.UUID, repo: str, run_id: uuid.UUID) -> Path:
    """The workspace's mirror of ``repo``, fetched first when code host credentials exist.

    Raises :class:`RepositoryUnavailable` with no credentials and no mirror.
    """
    objective = AgentObjective(
        objective="mirror",
        context={
            "repo_full_name": repo,
            "workspace_id": str(workspace_id),
            "workflow_run_id": str(run_id),
        },
    )
    return Path(str(resolve_run_repository(objective).context["repo_path"]))


def _git_env(token: str | None, git_env: Callable[[str], dict[str, str]]) -> dict[str, str]:
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(git_env(token) if token else {})}


class MirrorFetchFailed(subprocess.CalledProcessError):
    """A clone or fetch git refused, with git's own reason, secrets removed (#643)."""

    def __str__(self) -> str:
        return f"{super().__str__()}: {self.stderr}" if self.stderr else super().__str__()


@contextmanager
def _mirror_lock(path: Path) -> Iterator[None]:
    """One clone or fetch of the mirror ``path`` at a time, across processes (#643).

    Two fetches into one repository race on its ref locks, and the loser fails.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / f"{path.name}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # released when the file closes
        yield


#: A ref name git prints, standing alone or quoted (so never inside a URL).
_REF_NAME = re.compile(r"(?<![^\s'\"])(refs/[^\s'\"]+)")
_URL_USERINFO = re.compile(r"(?<=://)[^/@\s]+@")


def _redact_git(text: str, token: str | None) -> str:
    """``text`` without the token, credentials or URL userinfo, ref names kept (#643, #700).

    Ref names are not secrets, but a long one looks like key material to the
    redactor's entropy check, and they are what explains a ref clash.
    """
    redactor = SecretRedactor()
    if token:
        redactor.register_known_secret(token)
    parts = _REF_NAME.split(_URL_USERINFO.sub(f"{REDACTED}@", text))
    return "".join(
        ((part.replace(token, REDACTED) if token else part) if i % 2 else redactor.redact(part))
        for i, part in enumerate(parts)
    )


def _mirror_git(argv: list[str], token: str | None, **kwargs: Any) -> str:
    try:
        return subprocess.run(  # nosec B603  # git with an argv list; no shell
            argv, check=True, capture_output=True, text=True, **kwargs
        ).stdout
    except subprocess.CalledProcessError as exc:
        argv = [_redact_git(str(arg), token) for arg in exc.cmd]
        reason = _redact_git(exc.stderr or "", token).strip()
        raise MirrorFetchFailed(exc.returncode, argv, stderr=reason) from None


def _dirs(ref: str) -> Iterator[str]:
    """The directories a branch ref needs: ``refs/heads/a/b/c`` needs ``…/a`` and ``…/a/b``."""
    parts = ref.split("/")
    for end in range(3, len(parts)):
        yield "/".join(parts[:end])


def _ref_clashes(ours: Iterable[str], theirs: Iterable[str]) -> Iterator[tuple[str, str]]:
    """``(their ref, our ref)`` pairs git can't hold together: one is a directory of the other."""
    have = set(ours)
    under = {d: ref for ref in have for d in _dirs(ref)}
    for ref in theirs:
        if ref in under:
            yield ref, under[ref]
        elif clash := next((d for d in _dirs(ref) if d in have), None):
            yield ref, clash


def _unfetched(git: list[str], path: Path, remote_heads: Iterable[str]) -> list[str]:
    """Negative refspecs for the branches a fetch leaves alone (#181, #643, #700).

    Every run branch, whatever its prefix: they are made here and only pushed. Every
    branch a worktree has checked out: git refuses a fetch into one, failing the whole
    fetch. And every remote branch that clashes with a branch here, such as remote
    ``p`` next to our ``p/run-<id>``: git can't hold both, failing the whole fetch.
    """
    listing = _mirror_git(
        [*git, "for-each-ref", "--format=%(refname) %(worktreepath)", "refs/heads/"],
        None,
        cwd=path,
    )
    held = [line.partition(" ") for line in listing.splitlines()]
    own = path.resolve()  # the bare mirror's own HEAD branch has no checkout
    skip = [
        f"^{ref}"
        for ref, _, tree in held
        if (tree and Path(tree).resolve() != own) or RUN_BRANCH.search(ref)
    ]
    for theirs, ours in _ref_clashes((ref for ref, _, _ in held), remote_heads):
        logger.warning(
            "mirror %s: not fetching remote branch %s, it clashes with the mirror's %s;"
            " rename or delete one of them",
            path,
            theirs,
            ours,
        )
        skip.append(f"^{theirs}")
    return skip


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
    One clone or fetch of a mirror runs at a time (#643); a failure keeps git's
    reason in its message. A remote branch whose name clashes with one here (``p``
    next to ``p/run-<id>``, or the reverse) is skipped with a warning (#700).
    """
    owner, name = split_repo_name(repo_full_name)
    path = root / owner / name
    git = ["git", "-c", "core.hooksPath=/dev/null"]
    env = _git_env(token, git_env)
    with _mirror_lock(path):
        if not (path / "HEAD").is_file():
            _mirror_git([*git, "clone", "--bare", "--quiet", remote_url, str(path)], token, env=env)
        else:
            # One round trip for the remote's branches, so a ref clash is skipped, not fatal.
            listing = _mirror_git(
                [*git, "ls-remote", "--heads", remote_url], token, cwd=path, env=env
            )
            heads = [line.partition("\t")[2] for line in listing.splitlines()]
            # On stdin: one negative refspec per held branch can outgrow an argv.
            refspecs = ["+refs/heads/*:refs/heads/*", *_unfetched(git, path, heads)]
            _mirror_git(
                [*git, "fetch", "--quiet", "--stdin", remote_url],
                token,
                cwd=path,
                env=env,
                input="\n".join(refspecs) + "\n",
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
    "RUN_BRANCH",
    "MirrorFetchFailed",
    "RepositoryUnavailable",
    "ensure_mirror",
    "mirrors_dir",
    "objective_for_task",
    "resolve_run_repository",
    "run_mirror",
    "split_repo_name",
    "workspace_mirrors",
]
