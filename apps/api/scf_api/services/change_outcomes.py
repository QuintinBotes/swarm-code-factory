"""Change outcomes, reverts and interventions from GitHub deliveries (spec 005 FR-009, #196).

Called by the GitHub webhook after its signature check, beside the PR outcome
feedback of spec J. Every write is keyed so a redelivery writes nothing new:

* ``pull_request`` ``closed`` stores the run's outcome (landed or closed) and its
  time. A later outcome replaces an earlier close; a landing is never replaced.
  A landing keeps its merge commit's full hash: the deploy gate finds the change's
  risk class by it (#335).
  A landing also keeps when the run's first commit was authored (#227).
  ``reopened`` removes a close it follows: the pull request is open again.
* A landed pull request whose body carries GitHub's revert reference
  (``Reverts owner/repo#N``) marks change ``N`` of the same repository reverted.
* ``pull_request_review`` ``submitted`` with state ``changes_requested`` records a
  ``review_changes_requested`` intervention, keyed by the review id. Any other
  submitted review by a person is a ``review_comment``: a touch, not an intervention
  (#611).
* ``pull_request`` ``synchronize`` whose sender is not the account that opened the
  pull request (SCF's own identity on a run's pull request) records a
  ``foreign_commit`` intervention, keyed by the pushed head.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scf_api.services.audit import SqlAuditWriter
from scf_api.services.repairs import original_change_id
from scf_contracts.audit import AuditEvent
from scf_contracts.run_context import PR_GROUP_KEY, PULL_REQUEST_KEY
from scf_db.models import (
    AgentRun,
    AuditLog,
    ChangeOutcome,
    IntegrationQueueEntry,
    RunIntervention,
    WorkflowRun,
)
from scf_db.models.factory_metrics import CHANGE_CLOSED, CHANGE_LANDED
from scf_integrations.errors import GitHubError
from scf_integrations.github import GitHubClient
from scf_obs.analytics.factory import (
    FOREIGN_COMMIT,
    REVIEW_CHANGES_REQUESTED,
    REVIEW_COMMENT,
)
from scf_obs.metrics import get_metrics
from scf_workflow.temporal.payloads import ChangeIntegrated

__all__ = [
    "Integration",
    "Revision",
    "integration_for_delivery",
    "integration_on_host",
    "record_change_event",
    "record_revision",
    "revision_for_review",
]

#: The first line GitHub's "Revert" button writes into the new pull request's body.
_REVERT_RE = re.compile(r"(?m)^Reverts ([\w.-]+/[\w.-]+)#(\d{1,9})\b")
#: A full commit hash: SHA-1 or SHA-256 hex. Anything else is not keyed or stored.
_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _time(raw: object) -> datetime:
    """A delivery's ISO 8601 time; now when it is absent or malformed."""
    try:
        return _utc(datetime.fromisoformat(raw)) if isinstance(raw, str) else datetime.now(UTC)
    except ValueError:
        return datetime.now(UTC)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _login(value: object) -> str | None:
    login = value.get("login") if isinstance(value, dict) else None
    return login if isinstance(login, str) and login else None


def _by_a_person(reviewer: object, author: object) -> bool:
    """The reviewer is named and is neither a bot nor SCF, whose account opened the change."""
    login = _login(reviewer)
    if login is None or not isinstance(reviewer, dict) or reviewer.get("type") == "Bot":
        return False
    return login.casefold() != (_login(author) or "").casefold()


def record_change_event(
    session: Session,
    *,
    run: AgentRun | None,
    event_type: str,
    payload: dict[str, Any],
    repo_full_name: str | None,
    number: int | None,
) -> None:
    """Record what this delivery says about ``run``'s change; commits the session.

    ``run`` is :func:`resolve_run_for_pull_request`'s answer for the delivery. With
    none, only a revert is recorded, against the change it names.
    """
    pull_request = payload.get("pull_request")
    if not isinstance(pull_request, dict):
        return
    action = payload.get("action")
    ended: tuple[str, float | None] | None = None
    if event_type == "pull_request" and action == "closed":
        merged = pull_request.get("merged") is True
        at = _time(pull_request.get("merged_at" if merged else "closed_at"))
        if merged:
            _mark_reverted(session, pull_request.get("body"), repo_full_name, number, at)
        if run is not None and repo_full_name and number is not None:
            outcome = CHANGE_LANDED if merged else CHANGE_CLOSED
            sha = pull_request.get("merge_commit_sha") if merged else None
            merge_sha = sha if isinstance(sha, str) and _SHA_RE.fullmatch(sha) else None
            first = _first_commit(run) if merged else None
            if _record_outcome(session, run, repo_full_name, number, outcome, at, merge_sha, first):
                opened = pull_request.get("created_at") if merged else None
                ended = outcome, (at - _time(opened)).total_seconds() if opened else None
    elif run is None:
        return
    elif event_type == "pull_request" and action == "reopened":
        # Open again until it closes again: the close it undid no longer settles the run.
        existing = session.scalar(select(ChangeOutcome).where(ChangeOutcome.agent_run_id == run.id))
        reopened_at = _time(pull_request.get("updated_at"))
        if (
            existing
            and existing.outcome == CHANGE_CLOSED
            and reopened_at > _utc(existing.outcome_at)
        ):
            session.delete(existing)
    elif event_type == "pull_request" and action == "synchronize":
        sender, author = _login(payload.get("sender")), _login(pull_request.get("user"))
        after = payload.get("after")
        is_sha = isinstance(after, str) and _SHA_RE.fullmatch(after) is not None
        if sender and author and is_sha and sender.casefold() != author.casefold():
            at = _time(pull_request.get("updated_at"))
            _record_intervention(session, run, FOREIGN_COMMIT, f"commit:{after}", at)
    elif event_type == "pull_request_review" and action == "submitted":
        review = payload.get("review")
        review = review if isinstance(review, dict) else {}
        state = str(review.get("state") or "").lower()
        review_id = review.get("id")
        if type(review_id) is int:
            at, key = _time(review.get("submitted_at")), f"review:{review_id}"
            if state == "changes_requested":
                _record_intervention(session, run, REVIEW_CHANGES_REQUESTED, key, at)
            elif _by_a_person(review.get("user"), pull_request.get("user")):
                _record_intervention(session, run, REVIEW_COMMENT, key, at)
    try:
        session.commit()
    except IntegrityError:  # a concurrent redelivery wrote the same row first
        session.rollback()
        return
    if ended is not None:  # once per outcome: a redelivery records none
        get_metrics().record_pr_outcome(outcome=ended[0], time_to_merge_seconds=ended[1])


def _record_outcome(
    session: Session,
    run: AgentRun,
    repo: str,
    number: int,
    outcome: str,
    at: datetime,
    merge_sha: str | None,
    first_commit_at: datetime | None,
) -> bool:
    """Store the outcome; false when the row already says it."""
    existing = session.scalar(select(ChangeOutcome).where(ChangeOutcome.agent_run_id == run.id))
    if existing is None:
        session.add(
            ChangeOutcome(
                workspace_id=run.workspace_id,
                agent_run_id=run.id,
                original_change_id=original_change_id(session, run),
                repo_full_name=repo,
                pr_number=number,
                outcome=outcome,
                outcome_at=at,
                merge_commit_sha=merge_sha,
                first_commit_at=first_commit_at,
            )
        )
    elif existing.outcome == CHANGE_CLOSED and at > _utc(existing.outcome_at):
        existing.outcome, existing.outcome_at = outcome, at
        existing.merge_commit_sha = merge_sha
        existing.first_commit_at = first_commit_at
    else:
        return False
    return True


def _first_commit(run: AgentRun) -> datetime | None:
    """When ``run``'s first commit was authored, as its worker recorded it (#227).

    Read from the run, never from GitHub: ``None`` when the run did not record it.
    """
    artifacts = (run.output or {}).get("artifacts")
    raw = artifacts.get("first_commit_at") if isinstance(artifacts, dict) else None
    try:
        return _utc(datetime.fromisoformat(raw)).astimezone(UTC) if isinstance(raw, str) else None
    except ValueError:
        return None


def _record_intervention(
    session: Session, run: AgentRun, kind: str, source_key: str, at: datetime
) -> None:
    seen = session.scalar(
        select(RunIntervention.id).where(
            RunIntervention.agent_run_id == run.id,
            RunIntervention.kind == kind,
            RunIntervention.source_key == source_key,
        )
    )
    if seen is None:
        session.add(
            RunIntervention(
                workspace_id=run.workspace_id,
                agent_run_id=run.id,
                kind=kind,
                source_key=source_key,
                occurred_at=at,
            )
        )


def _mark_reverted(
    session: Session, body: object, repo: str | None, number: int | None, at: datetime
) -> None:
    match = _REVERT_RE.search(body) if isinstance(body, str) else None
    if match is None or not repo or match.group(1).casefold() != repo.casefold():
        return
    original = int(match.group(2))
    if original == number:
        return
    for row in session.scalars(
        select(ChangeOutcome).where(
            ChangeOutcome.repo_full_name == repo,
            ChangeOutcome.pr_number == original,
            ChangeOutcome.outcome == CHANGE_LANDED,
            ChangeOutcome.reverted_at.is_(None),
        )
    ):
        row.reverted_at, row.reverted_by_pr_number = at, number


#: The audit action recording what became of a review that requested changes (#387).
REVIEW_REVISION = "github.review_revision"
#: GitHub logins (and App bots): what may name a reviewer in an API path.
_LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?")
#: The bounds a revision's review carries into the run (ADR-0014).
MAX_REVIEW_BODY_CHARS = 4_000
MAX_REVIEW_COMMENTS = 20
MAX_REVIEW_COMMENT_CHARS = 1_000
_WRITERS = frozenset({"admin", "maintain", "write"})

ClientFactory = Callable[[Session, uuid.UUID, str], GitHubClient | None]


@dataclass(frozen=True)
class Revision:
    """A review to send ``workflow_run_id`` back to work with."""

    workspace_id: uuid.UUID
    workflow_run_id: uuid.UUID
    reviewer: str
    payload: dict[str, Any]


def revision_for_review(
    session: Session,
    *,
    run: AgentRun,
    review: dict[str, Any],
    repo_full_name: str,
    number: int,
    client_for: ClientFactory,
) -> Revision | None:
    """The revision a ``changes_requested`` review asks of ``run``, or ``None`` (#387).

    ``None`` once the review was submitted before (a redelivery), or when it is
    ignored: the run is not governed, the reviewer lacks write permission on the
    repository, or GitHub cannot say. Each ignore is audited with its reason.
    """
    review_id, login = review.get("id"), _login(review.get("user"))
    if type(review_id) is not int:
        return None
    if run.workflow_run_id is None:
        record_revision(session, run=run, review_id=review_id, reason="not_governed")
        return None
    if review_id in _submitted_reviews(session, run.workflow_run_id):
        return None
    if login is None or not _LOGIN_RE.fullmatch(login):
        record_revision(session, run=run, review_id=review_id, reason="no_reviewer")
        return None
    try:
        client = client_for(session, run.workspace_id, repo_full_name)
        if client is None:
            raise GitHubError("no GitHub App credentials for this workspace")
        try:
            if client.collaborator_permission(repo_full_name, login) not in _WRITERS:
                record_revision(session, run=run, review_id=review_id, reason="no_write_access")
                return None
            comments = client.list_comments_for_review(repo_full_name, number, review_id)
        finally:
            client.close()
    except GitHubError:
        record_revision(session, run=run, review_id=review_id, reason="github_unavailable")
        return None
    payload = {
        "review_id": review_id,
        "repository": repo_full_name,
        "reviewer": login,
        "pr_number": number,
        "body": str(review.get("body") or "")[:MAX_REVIEW_BODY_CHARS],
        "comments": [
            {"path": c.path, "line": c.line, "body": (c.body or "")[:MAX_REVIEW_COMMENT_CHARS]}
            for c in comments[:MAX_REVIEW_COMMENTS]
        ],
    }
    return Revision(run.workspace_id, run.workflow_run_id, login, payload)


def record_revision(
    session: Session, *, run: AgentRun, review_id: int, reason: str | None = None
) -> None:
    """Audit that review ``review_id`` was submitted to ``run``'s workflow, or why not."""
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=run.workspace_id,
            action=REVIEW_REVISION,
            actor_type="system",
            target_type="workflow_run" if run.workflow_run_id else "agent_run",
            target_id=run.workflow_run_id or run.id,
            result="success" if reason is None else "ignored",
            reason=reason,
            details={"review_id": review_id, "submitted": reason is None},
        )
    )
    session.commit()


def _submitted_reviews(session: Session, workflow_run_id: uuid.UUID) -> set[Any]:
    rows = session.scalars(
        select(AuditLog.details).where(
            AuditLog.action == REVIEW_REVISION, AuditLog.target_id == workflow_run_id
        )
    )
    return {d.get("review_id") for d in rows if isinstance(d, dict) and d.get("submitted")}


@dataclass(frozen=True)
class Integration:
    """A governed run whose pull request was integrated, and how (#614)."""

    workspace_id: uuid.UUID
    workflow_run_id: uuid.UUID
    change: ChangeIntegrated


def integration_on_host(pull_request: dict[str, Any], *, queued: bool) -> ChangeIntegrated:
    """Who integrated ``pull_request``, as the host tells it (#614).

    ``queued``: SCF's integration queue held the change, so an app account that
    integrated it did so for the policy. A person is named.
    """
    merged_by = pull_request.get("merged_by")
    login = _login(merged_by)
    details = {
        "pull_request": pull_request.get("number"),
        "commit": pull_request.get("merge_commit_sha"),
    }
    if login and isinstance(merged_by, dict) and merged_by.get("type") == "User":
        return ChangeIntegrated("integrated_by_person", f"github:{login}", details)
    if queued:
        return ChangeIntegrated("integrated_by_policy", details=details)
    return ChangeIntegrated("integrated_on_host", f"github:{login or 'unknown'}", details)


def integration_for_delivery(
    session: Session,
    *,
    run: AgentRun | None,
    pull_request: dict[str, Any],
    repo_full_name: str | None,
    number: int | None,
) -> Integration | None:
    """The governed run a ``closed`` delivery says was integrated, else ``None`` (#614).

    Only the pull request the run itself recorded counts: ``run`` may have been found
    by a branch name alone.
    """
    if run is None or run.workflow_run_id is None or pull_request.get("merged") is not True:
        return None
    governed = session.get(WorkflowRun, run.workflow_run_id)
    # shortcut: one merged pull request of a group is not the change, and nothing tells
    # when the last one merges; integrate the group once MultiRepoMerger does it (#195).
    if governed is not None and governed.context.get(PR_GROUP_KEY):
        return None
    if governed is None or (governed.context.get(PULL_REQUEST_KEY) or {}).get("number") != number:
        return None
    entry = IntegrationQueueEntry
    queued = session.scalar(
        select(entry.id)
        .where(
            entry.workspace_id == run.workspace_id,
            entry.repository == repo_full_name,
            entry.pr_number == number,
            entry.state != "left",
        )
        .limit(1)
    )
    change = integration_on_host(pull_request, queued=queued is not None)
    return Integration(run.workspace_id, run.workflow_run_id, change)
