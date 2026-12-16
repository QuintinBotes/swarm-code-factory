"""What a connected repository lacks for an unattended run (#609), and its autonomy (#624).

* ``GET /repositories/{connection_id}/readiness`` — the list admission refuses a run with.
* ``GET /repositories/{connection_id}/autonomy`` — the level, the policy's always-ask
  rules, each condition of the next level with its value, and the history.
* ``PUT /repositories/{connection_id}/autonomy`` — an admin confirms the pending
  proposal, or lowers the level.
* ``PUT /repositories/{connection_id}/autonomy/security-work`` — an admin records
  whether critical or high security work is open.

The connections themselves are managed under ``/integration/repositories``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal
from scf_api.enqueue import celery_app
from scf_api.routers._rbac import require_permission
from scf_api.routers.observability import get_factory_metrics_reader
from scf_api.services import autonomy
from scf_api.services.repositories import RepositoryNotFound, find_repository
from scf_contracts.risk import RiskRules
from scf_db.models import RepositoryConnection
from scf_obs.analytics.factory import SqlFactoryMetricsReader

router = APIRouter(prefix="/repositories", tags=["repositories"])

ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]
AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]

READINESS_TASK = "scf.repository.readiness"
RISK_RULES_TASK = "scf.repository.risk_rules"
#: How long the worker may take: it fetches the mirror and starts a sandbox.
READINESS_TIMEOUT_S = 120.0


class ReadinessGap(BaseModel):
    code: str
    detail: str


class RepositoryReadiness(BaseModel):
    repository: str
    ready: bool
    gaps: list[ReadinessGap]


#: ``(workspace, repository, base branch) -> gaps``, as the worker finds them.
ReadinessCheck = Callable[[uuid.UUID, str, str], list[dict[str, str]]]


def _ask_worker(task: str, workspace_id: uuid.UUID, repo: str, base: str) -> Any:
    pending = celery_app().send_task(
        task,
        args=[str(workspace_id), repo, base],
        expires=READINESS_TIMEOUT_S,  # a request no one waits for any more is not run
    )
    try:
        return pending.get(timeout=READINESS_TIMEOUT_S)
    finally:
        pending.forget()


def check_readiness(workspace_id: uuid.UUID, repo: str, base: str) -> list[dict[str, str]]:
    gaps: list[dict[str, str]] = _ask_worker(READINESS_TASK, workspace_id, repo, base)
    return gaps


def fetch_risk_rules(workspace_id: uuid.UUID, repo: str, base: str) -> dict[str, Any] | None:
    """The ``risk_rules`` of the policy on ``base``, as the worker reads it."""
    rules: dict[str, Any] | None = _ask_worker(RISK_RULES_TASK, workspace_id, repo, base)
    return rules


def get_readiness_check() -> ReadinessCheck:
    return check_readiness


CheckDep = Annotated[ReadinessCheck, Depends(get_readiness_check)]
RulesFetch = Callable[[uuid.UUID, str, str], dict[str, Any] | None]


def get_risk_rules_fetch() -> RulesFetch:
    return fetch_risk_rules


RulesDep = Annotated[RulesFetch, Depends(get_risk_rules_fetch)]
MetricsDep = Annotated[SqlFactoryMetricsReader, Depends(get_factory_metrics_reader)]


def _connection(session: DbSession, principal: Principal, connection_id: uuid.UUID) -> Any:
    try:
        return find_repository(session, principal.workspace_id, connection_id, active=True)
    except RepositoryNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "repository connection not found") from None


@router.get("/{connection_id}/readiness", response_model=RepositoryReadiness)
def get_readiness(
    connection_id: uuid.UUID, principal: ReaderDep, session: DbSession, check: CheckDep
) -> RepositoryReadiness:
    """Whether the repository could run unattended, and every gap if not.

    The reviewer and the adversary are read from the workspace's roles; a run also
    counts its project's own.
    """
    row = _connection(session, principal, connection_id)
    try:
        gaps = check(row.workspace_id, row.name, row.default_branch)
    except Exception as exc:  # a timeout, or the task failed: the worker could not answer
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail="worker_unavailable"
        ) from exc
    return RepositoryReadiness(
        repository=row.name, ready=not gaps, gaps=[ReadinessGap(**gap) for gap in gaps]
    )


class AutonomyStatus(BaseModel):
    repository: str
    #: ``supervised``, ``exception_only`` or ``dark``.
    level: str
    level_since: datetime
    #: ``supervised`` while the factory is paused or stopped here, whatever ``level`` says.
    effective_level: autonomy.Level
    proposed_level: str | None
    proposed_at: datetime | None
    #: What keeps a person in the loop at every level, from the repository's policy.
    always_ask: list[str]
    next_level: autonomy.Level | None
    #: Each condition of the next level's bar; all must pass for a proposal.
    conditions: list[autonomy.Condition]
    open_security_work: bool | None
    #: Every change of level, oldest first: ``from``, ``to``, ``cause``, ``actor``, ``at``.
    history: list[dict[str, Any]]


class AutonomyChangeIn(BaseModel):
    #: The pending proposal's level to confirm it, or any lower level.
    level: autonomy.Level
    reason: str = Field(min_length=1, max_length=500)


class SecurityWorkIn(BaseModel):
    #: Critical or high security work is open on the repository.
    open: bool


def _ready(check: ReadinessCheck, conn: RepositoryConnection) -> bool | None:
    try:
        return not check(conn.workspace_id, conn.name, conn.default_branch)
    except Exception:  # the worker could not answer: unknown, so not met
        return None


def _conditions(
    session: DbSession,
    row: Any,
    conn: RepositoryConnection,
    check: ReadinessCheck,
    metrics: SqlFactoryMetricsReader,
) -> list[autonomy.Condition]:
    ev = autonomy.gather(
        session, row, conn.name, metrics, now=datetime.now(UTC), ready=_ready(check, conn)
    )
    return autonomy.next_conditions(ev, row.level)


def _status(
    session: DbSession,
    conn: RepositoryConnection,
    check: ReadinessCheck,
    fetch: RulesFetch,
    metrics: SqlFactoryMetricsReader,
) -> AutonomyStatus:
    row = autonomy.autonomy_row(session, conn)
    try:
        raw = fetch(conn.workspace_id, conn.name, conn.default_branch)
        rules = RiskRules.model_validate(raw) if raw is not None else None
    except Exception:  # unknown policy: report it as unreadable, which asks for a person
        rules = None
    status_ = AutonomyStatus(
        repository=conn.name,
        level=row.level,
        level_since=row.level_since,
        effective_level=autonomy.effective_level(session, conn.workspace_id, conn.name),
        proposed_level=row.proposed_level,
        proposed_at=row.proposed_at,
        always_ask=autonomy.always_ask(rules),
        next_level=autonomy.next_level(row.level),
        conditions=_conditions(session, row, conn, check, metrics),
        open_security_work=row.open_security_work,
        history=row.history,
    )
    session.commit()  # the row, made at supervised on first sight
    return status_


@router.get("/{connection_id}/autonomy", response_model=AutonomyStatus)
def get_autonomy(
    connection_id: uuid.UUID,
    principal: ReaderDep,
    session: DbSession,
    check: CheckDep,
    fetch: RulesDep,
    metrics: MetricsDep,
) -> AutonomyStatus:
    """The repository's level and what the next one needs; a missing input is not met."""
    conn = _connection(session, principal, connection_id)
    return _status(session, conn, check, fetch, metrics)


@router.put("/{connection_id}/autonomy", response_model=AutonomyStatus)
def put_autonomy(
    connection_id: uuid.UUID,
    body: AutonomyChangeIn,
    principal: AdminDep,
    session: DbSession,
    check: CheckDep,
    fetch: RulesDep,
    metrics: MetricsDep,
) -> AutonomyStatus:
    """Confirm the pending proposal (one level up), or lower the level; audited.

    409 for a raise with no proposal for that level, or whose bar is not met now.
    """
    conn = _connection(session, principal, connection_id)
    row = autonomy.autonomy_row(session, conn)
    try:
        autonomy.change_level(
            session,
            row,
            body.level,
            actor_id=principal.user_id,
            reason=body.reason,
            conditions=lambda: _conditions(session, row, conn, check, metrics),
        )
    except autonomy.AutonomyRefused as exc:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    return _status(session, conn, check, fetch, metrics)


@router.put("/{connection_id}/autonomy/security-work", response_model=AutonomyStatus)
def put_security_work(
    connection_id: uuid.UUID,
    body: SecurityWorkIn,
    principal: AdminDep,
    session: DbSession,
    check: CheckDep,
    fetch: RulesDep,
    metrics: MetricsDep,
) -> AutonomyStatus:
    """Record whether critical or high security work is open; open work trips the fuse."""
    conn = _connection(session, principal, connection_id)
    row = autonomy.autonomy_row(session, conn)
    autonomy.record_security_work(session, row, open_work=body.open, actor_id=principal.user_id)
    return _status(session, conn, check, fetch, metrics)
