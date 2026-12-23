"""A run's pull request: its state, checks, reviews and first merge blocker (#388).

:func:`blocked_reason` is a pure function over a :class:`Snapshot`, so the order
is tested without HTTP. GitHub is read with the run's own workspace's App
(#186), narrowed to the run's repository and read permissions, and each token
issued is audited, as the worker does. Answers are cached per pull request
head; a GitHub failure serves the last known answer marked stale.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from scf_api.auth.service import get_auth_service
from scf_api.services.audit import SqlAuditWriter
from scf_api.services.context_service import _recorded_pr, _run_repo
from scf_api.services.repositories import on_gitlab
from scf_api.settings import get_settings
from scf_contracts import PRState, PullRequest
from scf_contracts.audit import AuditEvent
from scf_db.models import AgentRun, ApprovalRequest, ApprovalStatus, RepositoryConnection
from scf_integrations.errors import GitHubError
from scf_integrations.github import GitHubClient, Review
from scf_integrations.github_auth import (
    WORKSPACE_SECRET_NAME,
    InstallationTokenProvider,
    load_private_key,
)

#: All a status read needs; Administration read is not asked for, so classic
#: branch protection reads as absent and only rulesets name required checks.
READ_PERMISSIONS = {"pull_requests": "read", "checks": "read"}

BlockedCode = Literal[
    "draft",
    "checks_failing",
    "checks_pending",
    "required_check_missing",
    "changes_requested",
    "needs_approval",
    "merge_conflict",
    "base_behind",
    "scf_gate_held",
    "unknown",
]

_PASSING = frozenset({"success", "neutral", "skipped"})
#: GitHub's ``mergeable_state`` values that mean nothing blocks; anything else,
#: ``unknown`` (computed lazily) included, is not read as clear.
_CLEAR = frozenset({"clean", "has_hooks", "unstable"})
_VERDICTS = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})


class BlockedReason(BaseModel):
    code: BlockedCode
    detail: str | None = None


class CheckSummary(BaseModel):
    passed: int
    failed: int
    pending: int
    failing: list[str]


class ReviewerState(BaseModel):
    reviewer: str
    state: str


class PullRequestStatus(BaseModel):
    number: int
    url: str | None
    state: PRState
    draft: bool
    head_commit: str | None
    checks: CheckSummary
    reviews: list[ReviewerState]
    mergeable_state: str | None
    blocked_reason: BlockedReason | None
    #: True when GitHub could not be read and this is the last known answer.
    stale: bool = False


@dataclass(frozen=True)
class Snapshot:
    """What GitHub and SCF say about one pull request at one moment."""

    state: PRState
    checks: Sequence[Mapping[str, Any]] = ()
    #: Reviewer -> their latest review state.
    reviews: Mapping[str, str] = field(default_factory=dict)
    mergeable: bool | None = None
    mergeable_state: str | None = None
    required_checks: Sequence[str] = ()
    required_approvals: int = 0
    gate_held: bool = False


def _names(checks: Iterable[Mapping[str, Any]]) -> list[str]:
    return sorted(str(c.get("name")) for c in checks)


def _failing(checks: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [
        c for c in checks if c.get("status") == "completed" and c.get("conclusion") not in _PASSING
    ]


def _pending(checks: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [c for c in checks if c.get("status") != "completed"]


def blocked_reason(s: Snapshot) -> BlockedReason | None:
    """The first reason that holds, in the order #388 fixes; ``None`` when none does."""
    if s.state in (PRState.MERGED, PRState.CLOSED):
        return None
    ran = {c.get("name") for c in s.checks}
    missing = [name for name in s.required_checks if name not in ran]
    changes = sorted(u for u, state in s.reviews.items() if state == "CHANGES_REQUESTED")
    approvals = sum(state == "APPROVED" for state in s.reviews.values())
    reasons: list[tuple[BlockedCode, bool, str | None]] = [
        ("draft", s.state is PRState.DRAFT, None),
        ("checks_failing", bool(_failing(s.checks)), ", ".join(_names(_failing(s.checks)))),
        ("checks_pending", bool(_pending(s.checks)), ", ".join(_names(_pending(s.checks)))),
        ("required_check_missing", bool(missing), ", ".join(missing)),
        ("changes_requested", bool(changes), ", ".join(changes)),
        ("needs_approval", approvals < s.required_approvals, f"{approvals}/{s.required_approvals}"),
        ("merge_conflict", s.mergeable is False or s.mergeable_state == "dirty", None),
        ("base_behind", s.mergeable_state == "behind", None),
        ("scf_gate_held", s.gate_held, None),
        ("unknown", s.mergeable_state not in _CLEAR, s.mergeable_state),
    ]
    return next(
        (
            BlockedReason(code=code, detail=detail or None)
            for code, holds, detail in reasons
            if holds
        ),
        None,
    )


def latest_reviews(reviews: Iterable[Review]) -> dict[str, str]:
    """Each reviewer's latest state; a plain comment never replaces a verdict, as on GitHub."""
    latest: dict[str, str] = {}
    for review in reviews:  # GitHub lists reviews oldest first
        if (
            review.user
            and review.state
            and (review.state in _VERDICTS or review.user not in latest)
        ):
            latest[review.user] = review.state
    return latest


def read_status(
    client: GitHubClient, repo: str, number: int, *, gate_held: bool
) -> PullRequestStatus:
    """Read one pull request from GitHub and derive its blocked reason."""
    raw = client.get_pull_request(repo, number)
    head = (raw.get("head") or {}).get("sha")
    base = (raw.get("base") or {}).get("ref") or "main"
    if raw.get("merged"):
        state = PRState.MERGED
    elif raw.get("state") == "closed":
        state = PRState.CLOSED
    else:
        state = PRState.DRAFT if raw.get("draft") else PRState.OPEN
    # shortcut: check runs only, not legacy commit statuses; a required context reported
    # as a status reads as missing. Upgrade when a repository needs status contexts.
    checks = client.check_runs_for_ref(repo, head) if head else []
    reviews = latest_reviews(client.list_reviews(PullRequest(repo=repo, number=number)))
    required_checks, required_approvals = client.merge_rules(repo, base)
    snapshot = Snapshot(
        state=state,
        checks=checks,
        reviews=reviews,
        mergeable=raw.get("mergeable"),
        mergeable_state=raw.get("mergeable_state"),
        required_checks=required_checks,
        required_approvals=required_approvals,
        gate_held=gate_held,
    )
    return PullRequestStatus(
        number=number,
        url=raw.get("html_url"),
        state=state,
        draft=bool(raw.get("draft")),
        head_commit=head,
        checks=CheckSummary(
            passed=len(checks) - len(_failing(checks)) - len(_pending(checks)),
            failed=len(_failing(checks)),
            pending=len(_pending(checks)),
            failing=_names(_failing(checks)),
        ),
        reviews=[ReviewerState(reviewer=u, state=s) for u, s in sorted(reviews.items())],
        mergeable_state=raw.get("mergeable_state"),
        blocked_reason=blocked_reason(snapshot),
    )


class StatusCache:
    """Last answer per pull request, fresh for ``ttl`` seconds on the same head."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._entries: dict[tuple[Any, ...], tuple[str | None, float, PullRequestStatus]] = {}

    def fresh(self, key: tuple[Any, ...], head: str | None, ttl: float) -> PullRequestStatus | None:
        entry = self._entries.get(key)
        if entry and entry[0] == head and self._clock() - entry[1] < ttl:
            return entry[2]
        return None

    def last(self, key: tuple[Any, ...]) -> PullRequestStatus | None:
        entry = self._entries.get(key)
        return entry[2].model_copy(update={"stale": True}) if entry else None

    def put(self, key: tuple[Any, ...], head: str | None, status: PullRequestStatus) -> None:
        self._entries[key] = (head, self._clock(), status)


class PullRequestUnavailable(Exception):
    """GitHub could not be read and no earlier answer is cached."""


ClientFactory = Callable[[Session, uuid.UUID, str], GitHubClient | None]


def run_pull_request_status(
    session: Session,
    run: AgentRun,
    *,
    client_for: ClientFactory,
    cache: StatusCache,
    ttl: float,
) -> PullRequestStatus | None:
    """``run``'s pull request status, or ``None`` when the run has no pull request."""
    number, repo = _recorded_pr(run).get("number"), _run_repo(run)
    if not isinstance(number, int) or isinstance(number, bool) or not repo:
        return None
    artifacts = (run.output or {}).get("artifacts") or {}
    # The head the run last pushed: a new push is read afresh, whatever the TTL.
    head = artifacts.get("head_commit") if isinstance(artifacts, Mapping) else None
    key = (run.workspace_id, repo, number)
    cached = cache.fresh(key, head, ttl)
    if cached is not None:
        return cached
    for_run = [ApprovalRequest.agent_run_id == run.id]
    if run.workflow_run_id is not None:
        for_run.append(ApprovalRequest.workflow_run_id == run.workflow_run_id)
    gate_held = (
        session.scalar(
            select(ApprovalRequest.id)
            .where(
                ApprovalRequest.workspace_id == run.workspace_id,
                ApprovalRequest.status == ApprovalStatus.PENDING,
                or_(*for_run),
            )
            .limit(1)
        )
        is not None
    )
    try:
        client = client_for(session, run.workspace_id, repo)
        if client is None:
            raise GitHubError("no GitHub App credentials for this workspace")
        try:
            status = read_status(client, repo, number, gate_held=gate_held)
        finally:
            client.close()
    except GitHubError as exc:
        last = cache.last(key)
        if last is None:
            raise PullRequestUnavailable(str(exc)) from exc
        return last
    cache.put(key, head, status)
    return status


def workspace_github_client(
    session: Session,
    workspace_id: uuid.UUID,
    repo: str,
    *,
    permissions: dict[str, str] = READ_PERMISSIONS,
) -> GitHubClient | None:
    """A client for ``repo`` from the workspace's own App, or ``None`` (#186).

    It has only ``permissions``, which by default read.

    The installation is the one the workspace's active connection of ``repo``
    names, else the stored one. Only development falls back to the process-wide
    ``SCF_GITHUB_*`` App, as the worker's ``workspace_credentials`` does. ``None`` too
    for a repository on GitLab: one of its name on GitHub is another one.
    """
    settings = get_settings()
    vault = get_auth_service().vault
    stored = next(
        (s for s in vault.list_secrets(workspace_id) if s.name == WORKSPACE_SECRET_NAME), None
    )
    try:
        if stored is not None:
            data = json.loads(vault.get_secret(workspace_id, stored.id))
            app_id, key = str(data["app_id"]), str(data["private_key_pem"])
            installation = data.get("installation_id")
        elif settings.environment == "development" and settings.github_app_id:
            app_id, installation = settings.github_app_id, settings.github_installation_id
            key = load_private_key(settings.github_app_private_key_path)
        else:
            return None
    except (KeyError, TypeError, ValueError, GitHubError):  # malformed: unusable, never echoed
        return None
    if on_gitlab(session, workspace_id, repo):
        return None
    connected = session.scalar(
        select(RepositoryConnection.installation_id)
        .where(
            RepositoryConnection.workspace_id == workspace_id,
            RepositoryConnection.is_active.is_(True),
            RepositoryConnection.installation_id.is_not(None),
            (RepositoryConnection.repo_id == repo) | (RepositoryConnection.name == repo),
        )
        .limit(1)
    )
    installation = str(connected or installation or "")
    if not installation.isdigit() or len(installation) > 20:  # it becomes a URL path segment
        return None
    provider = InstallationTokenProvider(
        app_id=app_id,
        private_key_pem=key,
        installation_id=installation,
        base_url=settings.github_api_url,
        repositories=[repo.partition("/")[2]],
        permissions=permissions,
    )
    try:
        token = provider.token()
        expires_at = datetime.fromtimestamp(provider.expires_at, UTC).isoformat()
    finally:
        provider.close()
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=workspace_id,
            action="github.token_issued",
            actor_type="system",
            target_type="repository",
            details={
                "repository": repo,
                "installation_id": installation,
                "permissions": dict(permissions),
                "expires_at": expires_at,
            },
        )
    )
    session.commit()
    return GitHubClient(token=token, base_url=settings.github_api_url)
