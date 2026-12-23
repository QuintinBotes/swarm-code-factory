"""Where a run's policy is read, and the review rules PR gates carry (spec K §4.11).

A run reads ``.scf/policy.yaml`` (until 0.2.0, ``.forge/policy.yaml`` when that is
absent) from one place (#681): its base branch in the workspace's repository mirror,
at the commit :func:`pin_policy_commit` resolves before the run starts
(:data:`POLICY_COMMIT_KEY`), never the run's branch, so an agent cannot loosen its
own gates. The preflight, ``tests_command``, the criterion
proof, the declared checks, the diff gates and the risk rules all read that commit.

The review rules come from the task's base branch. They are stamped in the
shape the approval authorizer reads (``gate_payload["review_rules"]``), which
can only add requirements: the quorum is ``max(1, min_approvals)`` and
``ApprovalService.create`` keeps the larger of that and the default.

Fail closed (ADR-0007): only an absent or invalid policy stamps
``{"review_rules_source": "default"}`` (the task names no repository, the base
branch has no policy file, or the file does not parse or validate). Anything else (a
database error, a git failure or timeout, a repository whose mirror is missing
on this worker) raises, so ``scf.create_approval`` retries.
"""

from __future__ import annotations

import hashlib
import logging
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts import AgentObjective, Policy, RepoTarget
from scf_contracts.legacy_names import warn_once
from scf_db.models import Task
from scf_policy.loader import (
    LEGACY_POLICY_RELATIVE_PATH,
    POLICY_RELATIVE_PATH,
    PolicyFileRefused,
    load_policy,
)
from scf_worker.dispatch import split_repo_name, workspace_mirrors

logger = logging.getLogger(__name__)

DEFAULT_RULES_STAMP: dict[str, Any] = {"review_rules_source": "default"}

#: The objective context key, and agent run artifact, naming the commit a run's policy is read at.
POLICY_COMMIT_KEY = "policy_commit"


def base_branch(target: RepoTarget | None) -> str:
    """The branch a run on ``target`` starts from, as the run workspace picks it."""
    return target.base_branch if target else "main"


def policy_ref(objective: AgentObjective, artifacts: dict[str, Any] | None = None) -> str:
    """The commit (or, before one is pinned, the base branch) the run's policy is read at.

    After the loop, the commit the run recorded in ``artifacts`` wins: a run process
    pins its own when the objective it was handed carries none.
    """
    pinned = (artifacts or {}).get(POLICY_COMMIT_KEY) or objective.context.get(POLICY_COMMIT_KEY)
    return str(pinned) if pinned else base_branch(objective.primary_repo_target)


def pin_policy_commit(objective: AgentObjective) -> AgentObjective:
    """``objective`` with its base branch's current commit pinned as its policy commit.

    Resolved once, before the run, so every reader of the run's policy reads the same
    commit even if the base branch moves. Unchanged without a resolved repository.
    """
    repo_path = objective.context.get("repo_path")
    if not repo_path or objective.context.get(POLICY_COMMIT_KEY):
        return objective
    ref = base_branch(objective.primary_repo_target)
    context = {**objective.context, POLICY_COMMIT_KEY: _commit(Path(str(repo_path)), ref)}
    return objective.model_copy(update={"context": context})


def _mirror_for(
    factory: sessionmaker[Session], workspace_id: uuid.UUID, task_id: uuid.UUID
) -> tuple[Path, str] | None:
    """The mirror and base branch of the task's primary repository; ``None`` when it names none."""
    with factory() as session:
        task = session.get(Task, task_id)
        if task is None or task.workspace_id != workspace_id:
            raise LookupError(f"no task {task_id} in workspace {workspace_id}")
        targets = task.repo_targets
    target = AgentObjective(objective="review rules", repo_targets=targets).primary_repo_target
    if target is None:
        return None
    owner, name = split_repo_name(target.repo)
    mirror = workspace_mirrors(workspace_id) / owner / name
    if not mirror.is_dir():
        raise FileNotFoundError(f"no mirror of {target.repo} on this worker at {mirror}")
    return mirror, target.base_branch


def _git(mirror: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(mirror), *args],
        check=True,
        capture_output=True,
        timeout=10,
    ).stdout


class RefNotFound(subprocess.CalledProcessError):
    """A repository has no such branch or commit (#834)."""

    def __str__(self) -> str:
        return str(self.stderr)


def _commit(mirror: Path, ref: str) -> str:
    """The commit ``ref`` (a commit or a branch) names."""
    try:
        commit = _git(mirror, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:  # git itself failed
            raise
        repo = f"{mirror.parent.name}/{mirror.name}"
        reason = f"{repo} has no branch or commit {ref}"
        raise RefNotFound(exc.returncode, exc.cmd, stderr=reason) from None
    return commit.decode().strip()


def _policy_bytes(mirror: Path, ref: str) -> bytes | None:
    """The policy file at ``ref``, undecoded; ``None`` when ``ref`` has none."""
    ref = _commit(mirror, ref)
    for path in (POLICY_RELATIVE_PATH, LEGACY_POLICY_RELATIVE_PATH):
        if _git(mirror, "ls-tree", "--name-only", ref, "--", path.as_posix()).strip():
            if path is LEGACY_POLICY_RELATIVE_PATH:
                warn_once(path.as_posix(), POLICY_RELATIVE_PATH.as_posix())
            return _git(mirror, "show", f"{ref}:{path.as_posix()}")
    return None


def policy_sha256(mirror: Path, ref: str) -> str | None:
    """The digest of the policy file at ``ref``, as ``git show`` and ``sha256sum`` give it."""
    raw = _policy_bytes(mirror, ref)
    return hashlib.sha256(raw).hexdigest() if raw is not None else None


def run_policy(path: Path) -> Policy:
    """:func:`load_policy`, whose error a run records: it names each failing field and its
    error type, as the ``/policy`` routes do, and quotes nothing from the file."""
    try:
        return load_policy(path)
    except PolicyFileRefused:
        raise
    except ValidationError as exc:
        fields = ", ".join(
            f"{'.'.join(map(str, e['loc'])) or 'policy'} ({e['type']})" for e in exc.errors()
        )
        raise ValueError(f"policy file is not valid: {fields}") from None
    except (ValueError, yaml.YAMLError):
        raise ValueError("policy file is not a valid YAML mapping") from None


def policy_at(mirror: Path, ref: str) -> Policy | None:
    """The policy committed at ``ref`` (a commit or a branch); ``None`` when it has none.

    Raises ``ValueError`` when the file does not parse or validate (:func:`run_policy`).
    """
    raw = _policy_bytes(mirror, ref)
    if raw is None:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "policy.yaml"
        path.write_bytes(raw)
        return run_policy(path)


def review_rules_stamp(
    factory: sessionmaker[Session], *, workspace_id: uuid.UUID, task_id: uuid.UUID
) -> dict[str, Any]:
    """The ``gate_payload`` keys a ``pr`` gate for ``task_id`` carries."""
    found = _mirror_for(factory, workspace_id, task_id)
    try:
        policy = policy_at(*found) if found is not None else None
    except (ValueError, yaml.YAMLError):
        logger.warning(
            "invalid repo policy for task %s; the pr gate keeps the default rules",
            task_id,
            exc_info=True,
        )
        return dict(DEFAULT_RULES_STAMP)
    if policy is None:
        logger.info("task %s has no repo policy; the pr gate keeps the default rules", task_id)
        return dict(DEFAULT_RULES_STAMP)
    return {
        "review_rules": policy.review_rules.model_dump(mode="json"),
        "review_rules_source": "repo",
    }


__all__ = [
    "DEFAULT_RULES_STAMP",
    "POLICY_COMMIT_KEY",
    "base_branch",
    "pin_policy_commit",
    "policy_at",
    "policy_ref",
    "policy_sha256",
    "review_rules_stamp",
]
