"""Follow the facts behind spec approvals, once a minute with the world model's sweep (#775).

An approval whose facts could not be recorded is recorded here. A run goes on when a fact
behind its spec changes; its open pull request gets one comment that says how many, with a link.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from scf_api.services.spec_facts import changed_since_approval, settle
from scf_contracts import AgentObjective, CodeHost
from scf_contracts.run_context import PULL_REQUEST_KEY, PULL_REQUESTS_KEY, SPEC_FACTS_TOLD_KEY
from scf_db.models import RunStatus, Task, WorkflowRun
from scf_worker.code_hosts import run_code_host

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

__all__ = ["follow_spec_approvals", "tell_pull_requests"]

logger = logging.getLogger(__name__)

#: A comment is all this token may write.
_COMMENT = {"pull_requests": "write"}
#: How often a comment that can't be posted is tried.
_MAX_TRIES = 5
_OVER = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)


def follow_spec_approvals(
    factory: sessionmaker[Session], spec_root: str | Path, *, now: datetime
) -> None:
    for step in (lambda: settle(factory, spec_root, now=now), lambda: tell_pull_requests(factory)):
        try:
            step()
        except Exception:  # neither keeps the other, or the reading of documents, waiting
            logger.exception("could not follow the facts behind spec approvals")


def tell_pull_requests(
    factory: sessionmaker[Session], *, host_for: Callable[..., CodeHost | None] = run_code_host
) -> int:
    """Comment on each open run's pull request once per change; how many comments."""
    # shortcut: a line run's pull request is only in its station's outputs, so it gets the text
    # it opens with and no comment; read `pr_ref` there once lines run for long.
    with factory() as session:
        open_runs = session.execute(
            select(WorkflowRun.id, WorkflowRun.workspace_id, WorkflowRun.context, Task.spec_id)
            .join(Task, Task.id == WorkflowRun.task_id)
            .where(WorkflowRun.status.not_in(_OVER), Task.spec_id.is_not(None))
        ).all()
    told = 0
    for run_id, workspace_id, context, spec_id in open_runs:
        if spec_id is None or _pull_request(context or {}) is None:
            continue
        try:
            told += _tell(factory, host_for, run_id, workspace_id, spec_id)
        except Exception:  # one repository's trouble leaves the others alone
            logger.exception("could not tell run %s's pull request what changed", run_id)
    return told


def _tell(
    factory: sessionmaker[Session],
    host_for: Callable[..., CodeHost | None],
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    spec_id: uuid.UUID,
) -> bool:
    with factory() as session:
        changed = changed_since_approval(session, workspace_id=workspace_id, spec_id=spec_id)
        if changed is None:
            return False
        note, digest = changed
        run = session.scalars(
            select(WorkflowRun).where(WorkflowRun.id == run_id).with_for_update()
        ).one()
        before = run.context.get(SPEC_FACTS_TOLD_KEY) or {}
        tries = before.get("tries", 0) if before.get("digest") == digest else 0
        if before.get("digest") == digest and (before.get("told") or tries >= _MAX_TRIES):
            return False
        opened = _pull_request(run.context) or {}
        number = opened.get("number")
        task = session.get_one(Task, run.task_id)
        target = AgentObjective(
            objective=task.title, repo_targets=task.repo_targets
        ).primary_repo_target
        repo = opened.get("repository") or (target.repo if target is not None else None)
        # Counted before the comment is posted, so that trouble never posts it without end.
        _keep(run, {"digest": digest, "tries": tries + 1, "told": False})
        session.commit()
    if number is None or repo is None:
        return False
    host = host_for(workspace_id, repo, run_id=run_id, session_factory=factory)
    if host is None:
        return False
    host.comment_pr(repo, number, note, token=host.token(repo, _COMMENT))
    with factory() as session:
        run = session.scalars(
            select(WorkflowRun).where(WorkflowRun.id == run_id).with_for_update()
        ).one()
        _keep(run, {"digest": digest, "tries": tries + 1, "told": True})
        session.commit()
    return True


def _pull_request(context: dict[str, Any]) -> dict[str, Any] | None:
    """The run's pull request; of a group whose primary repository has none, the first (#381)."""
    group = context.get(PULL_REQUESTS_KEY) or [None]
    return context.get(PULL_REQUEST_KEY) or group[0]


def _keep(run: WorkflowRun, told: dict[str, Any]) -> None:
    run.context = {**run.context, SPEC_FACTS_TOLD_KEY: told}
