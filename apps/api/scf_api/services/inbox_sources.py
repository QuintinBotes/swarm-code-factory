"""Inbox items for deploy gates, spec questions, incidents and budgets (#617).

Each is read from the surface a person resolves it on and only for a caller who may:

* ``deploy_gate``: a deployment awaiting approval the caller may decide and has not;
* ``spec_question``: a spec not approved yet with an unanswered question;
* ``incident``: an open incident;
* ``budget_over_cap``: a budget past its amount, or one that cannot be evaluated;
* ``autonomy_proposal`` and ``autonomy_lowered``: a promotion to confirm, and a fuse
  trip of the last day (#624).

The first three take the write permission and the rest an admin.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from scf_api.auth.rbac import Permission, can
from scf_api.deps import Principal
from scf_api.schemas.inbox import InboxItem
from scf_api.services import autonomy
from scf_api.services.deployment_service import authorize_approver
from scf_api.services.incident_service import CLOSED_STATES, lifecycle
from scf_api.services.observability_analytics_service import ObservabilityAnalyticsService
from scf_contracts import SpecStatus
from scf_db.models import CostEvent, SpecVersion
from scf_db.models.deployment import Deployment, DeploymentApproval, Environment
from scf_db.models.enums import DeploymentState, IncidentState
from scf_db.models.planning import Incident
from scf_deploy.errors import SelfApprovalError, UnauthorizedApproverError
from scf_spec import FileSpecEngine

__all__ = ["source_items"]

logger = logging.getLogger(__name__)

_EPOCH = datetime.min.replace(tzinfo=UTC)
#: The incident states in which the work waits for a person's decision.
_INCIDENT_WAITS = frozenset({"awaiting_approval", "needs_human_input"})
_CLOSED = (IncidentState.RESOLVED, IncidentState.POSTMORTEM_CREATED)
#: The spec statuses before approval, in which a question can still change the spec.
_UNSETTLED = (SpecStatus.DRAFT, SpecStatus.CLARIFYING, SpecStatus.CHANGES_REQUESTED)
#: What names a budget's current period, so a breach in the next one is a new item.
_PERIOD = {"daily": "%Y-%m-%d", "weekly": "%G-W%V", "monthly": "%Y-%m"}


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return _EPOCH
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _urgency(waits: bool) -> Literal["blocking", "normal"]:
    return "blocking" if waits else "normal"


def _deploy_gates(session: Session, principal: Principal) -> list[InboxItem]:
    decided = select(DeploymentApproval.deployment_id).where(
        DeploymentApproval.approver_user_id == principal.user_id
    )
    rows = session.execute(
        select(Deployment, Environment)
        .join(Environment, Environment.id == Deployment.environment_id)
        .where(
            Deployment.workspace_id == principal.workspace_id,
            Deployment.state == DeploymentState.AWAITING_APPROVAL,
            Deployment.id.not_in(decided),
        )
    ).all()
    items = []
    for deployment, environment in rows:
        try:
            authorize_approver(session, deployment, environment, principal)
        except (SelfApprovalError, UnauthorizedApproverError):
            continue
        items.append(
            InboxItem(
                id=f"deploy:{deployment.id}",
                kind="deploy_gate",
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


def _incidents(session: Session, principal: Principal) -> list[InboxItem]:
    rows = session.scalars(
        select(Incident).where(
            Incident.workspace_id == principal.workspace_id,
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
            title=f"{row.key}: {row.title}",
            reason=f"{row.severity.value} incident, {lifecycle(row)}",
            urgency=_urgency(lifecycle(row) in _INCIDENT_WAITS),
            waiting_since=_utc(row.detected_at or row.created_at),
            link="/incidents",
        )
        for row in rows
    ]


def _budgets(
    session: Session, principal: Principal, analytics: ObservabilityAnalyticsService
) -> list[InboxItem]:
    now = datetime.now(UTC)
    items = []
    for budget, reason in analytics.over_cap(workspace_id=principal.workspace_id):
        spent = select(func.max(CostEvent.occurred_at)).where(
            CostEvent.workspace_id == principal.workspace_id
        )
        if budget.project_id is not None:
            spent = spent.where(CostEvent.project_id == budget.project_id)
        items.append(
            InboxItem(
                id=f"budget:{budget.id}:{now.strftime(_PERIOD[budget.period])}",
                kind="budget_over_cap",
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
    items: list[InboxItem] = []
    if can(principal.role, Permission.WRITE):
        items += _deploy_gates(session, principal)
        items += _spec_questions(session, principal, specs)
        items += _incidents(session, principal)
    if can(principal.role, Permission.ADMIN):
        items += _budgets(session, principal, analytics)
        items += autonomy.inbox_items(session, principal.workspace_id)
    return items
