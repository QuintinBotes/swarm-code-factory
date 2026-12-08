"""A repository target's base branch from its connection's default branch (#515)."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_contracts import RepoTarget
from scf_db.models import RepositoryConnection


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


__all__ = ["with_default_branch"]
