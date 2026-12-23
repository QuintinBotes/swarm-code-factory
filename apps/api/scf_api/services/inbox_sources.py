"""Inbox items for deploy gates, spec questions, incidents, budgets (#617) and pages (#625).

Each is read from the surface a person resolves it on and only for a caller who may:

* ``deploy_gate``: a deployment awaiting approval the caller may decide and has not;
* ``spec_question``: a spec not approved yet with an unanswered question;
* ``incident``: an open incident;
* ``budget_over_cap``: a budget past its amount, or one that cannot be evaluated;
* ``page``: what paged the workspace in the last week, until the caller marks it done.
* ``autonomy_proposal`` and ``autonomy_lowered``: a promotion to confirm, and a fuse
  trip of the last day (#624).
* ``spec_fact_changed``: a fact behind an approved spec changed, for the person who
  approved the spec and the one who last wrote it (#775).
* ``spec_facts_unrecorded``: the facts behind an approval could not be recorded yet, for
  the person who approved (#775).
* ``world_review`` and ``world_alert``: what the world model has waiting for a decision,
  as one item, and a source that its daily limit stopped or that keeps failing (#771).

All take the write permission but a budget, the autonomy items and an alert, which take
an admin, and the two spec fact items, which are for these people whatever their role.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from scf_api.auth.rbac import Permission, can
from scf_api.deps import Principal
from scf_api.schemas.inbox import InboxItem
from scf_api.services import autonomy, spec_facts, world_work
from scf_api.services.deployment_service import authorize_approver
from scf_api.services.incident_service import CLOSED_STATES, lifecycle
from scf_api.services.observability_analytics_service import ObservabilityAnalyticsService
from scf_contracts import SpecStatus
from scf_contracts.exception_reasons import ExceptionReason
from scf_db.models import CostEvent, Page, SpecVersion
from scf_db.models.deployment import Deployment, DeploymentApproval, Environment
from scf_db.models.enums import DeploymentState, IncidentState
from scf_db.models.planning import Incident
from scf_deploy.errors import SelfApprovalError, UnauthorizedApproverError
from scf_spec import FileSpecEngine

__all__ = ["source_items", "workspace_source_items"]

logger = logging.getLogger(__name__)

_EPOCH = datetime.min.replace(tzinfo=UTC)
#: The incident states in which the work waits for a person's decision.
_INCIDENT_WAITS = frozenset({"awaiting_approval", "needs_human_input"})
_CLOSED = (IncidentState.RESOLVED, IncidentState.POSTMORTEM_CREATED)
#: The spec statuses before approval, in which a question can still change the spec.
_UNSETTLED = (SpecStatus.DRAFT, SpecStatus.CLARIFYING, SpecStatus.CHANGES_REQUESTED)
#: How long a page stays in the inbox.
_PAGE_DAYS = timedelta(days=7)
#: What names a budget's current period, so a breach in the next one is a new item.
_PERIOD = {"daily": "%Y-%m-%d", "weekly": "%G-W%V", "monthly": "%Y-%m"}


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return _EPOCH
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _urgency(waits: bool) -> Literal["blocking", "normal"]:
    return "blocking" if waits else "normal"


def _deploy_gates(
    session: Session, workspace_id: uuid.UUID, principal: Principal | None = None
) -> list[InboxItem]:
    """The deployments awaiting approval; with a ``principal``, those they may decide."""
    waiting = (
        select(Deployment, Environment)
        .join(Environment, Environment.id == Deployment.environment_id)
        .where(
            Deployment.workspace_id == workspace_id,
            Deployment.state == DeploymentState.AWAITING_APPROVAL,
        )
    )
    if principal is not None:
        decided = select(DeploymentApproval.deployment_id).where(
            DeploymentApproval.approver_user_id == principal.user_id
        )
        waiting = waiting.where(Deployment.id.not_in(decided))
    items = []
    for deployment, environment in session.execute(waiting).all():
        if principal is not None:
            try:
                authorize_approver(session, deployment, environment, principal)
            except (SelfApprovalError, UnauthorizedApproverError):
                continue
        items.append(
            InboxItem(
                id=f"deploy:{deployment.id}",
                kind="deploy_gate",
                exception=ExceptionReason.DEPLOY_APPROVAL,
                title=f"Deploy {deployment.repo_id} to {deployment.environment_name}",
                reason=f"{deployment.environment_name} needs approval",
                urgency="blocking",
                waiting_since=_utc(deployment.requested_at or deployment.created_at),
                link="/deployments",
            )
        )
    return items


def _spec_questions(
    session: Session, principal: Principal, specs: FileSpecEngine
) -> list[InboxItem]:
    try:
        manifests = specs.list_specs()
    except OSError:
        # It must not take every other waiting item, and the badge, with it.
        logger.exception("the inbox could not read workspace %s's specs", principal.workspace_id)
        return []
    open_questions = {
        m.id: sum(not (q.resolution or "").strip() for q in m.open_questions)
        for m in manifests
        if m.status in _UNSETTLED
    }
    saved: dict[str, datetime] = dict(
        session.execute(
            select(SpecVersion.spec_key, func.max(SpecVersion.created_at))
            .where(
                SpecVersion.workspace_id == principal.workspace_id,
                SpecVersion.spec_key.in_([key for key, n in open_questions.items() if n]),
            )
            .group_by(SpecVersion.spec_key)
        ).all()
    )
    return [
        InboxItem(
            # A question asked later is a new item, so a mark on an earlier one does not hide it.
            id=f"spec:{m.id}:{len(m.open_questions)}",
            kind="spec_question",
            exception=ExceptionReason.SPEC_QUESTION,
            title=f"{m.id}: {m.name}",
            reason=f"{n} open question{'s' if n > 1 else ''}",
            # In ``clarifying`` the spec goes no further until it is answered.
            urgency=_urgency(m.status is SpecStatus.CLARIFYING),
            waiting_since=_utc(saved.get(m.id)),
            link="/specs",
        )
        for m in manifests
        if (n := open_questions.get(m.id))
    ]


def _incidents(session: Session, workspace_id: uuid.UUID) -> list[InboxItem]:
    rows = session.scalars(
        select(Incident).where(
            Incident.workspace_id == workspace_id,
            or_(
                Incident.lifecycle_state.not_in(CLOSED_STATES),
                # One made on the board has only its forward state.
                and_(Incident.lifecycle_state.is_(None), Incident.state.not_in(_CLOSED)),
            ),
        )
    )
    return [
        InboxItem(
            id=f"incident:{row.id}:{lifecycle(row)}",
            kind="incident",
            exception=ExceptionReason.INCIDENT,
            title=f"{row.key}: {row.title}",
            reason=f"{row.severity.value} incident, {lifecycle(row)}",
            urgency=_urgency(lifecycle(row) in _INCIDENT_WAITS),
            waiting_since=_utc(row.detected_at or row.created_at),
            link="/incidents",
        )
        for row in rows
    ]


def _pages(session: Session, workspace_id: uuid.UUID) -> list[InboxItem]:
    rows = session.scalars(
        select(Page).where(
            Page.workspace_id == workspace_id,
            Page.created_at >= datetime.now(UTC) - _PAGE_DAYS,
            # A run that paged is in the inbox itself.
            Page.key.not_like("run:%"),
        )
    )
    return [
        InboxItem(
            id=f"page:{row.id}",
            kind="page",
            exception=(reason := ExceptionReason(row.reason)),
            title=reason.value.replace("_", " ").capitalize(),
            reason="paged",
            urgency="normal",
            waiting_since=_utc(row.created_at),
            link=row.link,
        )
        for row in rows
    ]


def _budgets(
    session: Session, workspace_id: uuid.UUID, analytics: ObservabilityAnalyticsService
) -> list[InboxItem]:
    now = datetime.now(UTC)
    items = []
    for budget, reason in analytics.over_cap(workspace_id=workspace_id):
        spent = select(func.max(CostEvent.occurred_at)).where(
            CostEvent.workspace_id == workspace_id
        )
        if budget.project_id is not None:
            spent = spent.where(CostEvent.project_id == budget.project_id)
        items.append(
            InboxItem(
                id=f"budget:{budget.id}:{now.strftime(_PERIOD[budget.period])}",
                kind="budget_over_cap",
                exception=ExceptionReason.SPEND_CAP,
                title=f"Budget {budget.name}",
                reason=reason,
                # A hard cap refuses every run under it; ``ask`` wants a person (#626).
                urgency=_urgency(budget.hard_cap or budget.on_breach == "ask"),
                # When it went over is not recorded: its last spend is the nearest time.
                waiting_since=_utc(session.scalar(spent)),
                link="/observability",
            )
        )
    return items


def source_items(
    session: Session,
    *,
    principal: Principal,
    specs: FileSpecEngine,
    analytics: ObservabilityAnalyticsService,
) -> list[InboxItem]:
    """The items of these kinds the caller may act on, in no order."""
    workspace_id = principal.workspace_id
    items = spec_facts.inbox_items(session, workspace_id, principal.user_id)
    if can(principal.role, Permission.WRITE):
        items += _deploy_gates(session, workspace_id, principal)
        items += _spec_questions(session, principal, specs)
        items += _incidents(session, workspace_id)
        items += _pages(session, workspace_id)
        if principal.web_session:  # no key decides about the world model
            items += world_work.review_items(session, workspace_id, principal.user_id)
    if can(principal.role, Permission.ADMIN):
        items += world_work.alert_items(session, workspace_id)
        items += _budgets(session, workspace_id, analytics)
        items += autonomy.inbox_items(session, workspace_id)
    return items


def workspace_source_items(
    session: Session, *, workspace_id: uuid.UUID, analytics: ObservabilityAnalyticsService
) -> list[InboxItem]:
    """What these sources have waiting on anyone in a workspace, in no order.

    For the worker's digest: a spec's questions are in files only the API has.
    """
    return [
        *_deploy_gates(session, workspace_id),
        *_incidents(session, workspace_id),
        *_pages(session, workspace_id),
        *_budgets(session, workspace_id, analytics),
    ]
