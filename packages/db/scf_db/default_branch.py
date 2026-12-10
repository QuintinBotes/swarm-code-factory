"""A repository target's base branch from its connection's default branch (#515)."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_contracts import RepoTarget
from scf_db.models import RepositoryConnection, Task


def with_default_branch(
    session: Session, workspace_id: uuid.UUID, target: RepoTarget
) -> RepoTarget:
    """``target`` based on its repository's default branch when it names no base branch.

    ``RepoTarget.base_branch`` defaults to ``main``; a repository whose default
    branch is another (``develop``, ``master``) would otherwise be branched from
    a ref it does not have. An explicitly set base branch is kept.
    """
    if "base_branch" in target.model_fields_set:
        return target
    branch = session.scalar(
        select(RepositoryConnection.default_branch)
        .where(
            RepositoryConnection.workspace_id == workspace_id,
            RepositoryConnection.is_active.is_(True),
            (RepositoryConnection.repo_id == target.repo)
            | (RepositoryConnection.name == target.repo),
        )
        .limit(1)
    )
    return target.model_copy(update={"base_branch": branch}) if branch else target


def stored_target(target: RepoTarget) -> dict[str, object]:
    """``target`` as a task stores it: without a base branch nobody chose or resolved.

    Stored with ``main`` filled in, an unresolved base reads back as chosen, so a
    repository registered later with another default branch was still run from ``main``.
    """
    stored = target.model_dump(mode="json")
    if "base_branch" not in target.model_fields_set:
        del stored["base_branch"]
    return stored


def resolve_task_bases(session: Session, workspace_id: uuid.UUID, task: Task) -> bool:
    """Give each of ``task``'s targets that names no base branch its connection's default.

    Every step of a run reads the task's targets, so the first step to resolve a base
    stores it (the caller commits) and the checkout, the policy, the gates and the pull
    request all use that one branch. A target whose repository is not registered keeps
    no base; each run path refuses a repository the workspace has not connected.
    Returns whether a target changed.
    """
    changed, targets = False, []
    for raw in task.repo_targets or []:
        if isinstance(raw, dict) and "base_branch" not in raw:
            resolved = with_default_branch(session, workspace_id, RepoTarget.model_validate(raw))
            if "base_branch" in resolved.model_fields_set:
                raw, changed = {**raw, "base_branch": resolved.base_branch}, True
        targets.append(raw)
    if changed:
        task.repo_targets = targets
    return changed


__all__ = ["resolve_task_bases", "stored_target", "with_default_branch"]
