"""An outcome verdict for each landed change (spec 010 FR-013 to FR-016, #228).

:func:`decide_verdict` is the rule, a pure function of what happened after the change
shipped and the time now:

* ``unmeasured``: the change never reached its target environment.
* ``failed``: inside the observation window after its deployment finished, the
  deployment was rolled back, a later change reverted it (#196's revert detection,
  ``change_outcome.reverted_at``), or an incident was attributed to the deployment.
* ``pending``: no failure yet and the window is still open.
* ``unmeasured``: the window closed, but no health check is configured for the
  environment, or the deployment's health check did not pass.
* ``worked``: the window closed, the health check passed, and nothing failed.

The window is seven days unless the project's ``outcome_window_days`` setting says
otherwise. :class:`SqlOutcomeStore` keeps one current verdict per change in
``change_verdict``; a verdict that changes moves the old one into its history. Nothing
here names a person.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from pydantic import BaseModel

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from scf_db.models import ChangeOutcome, ChangeVerdict

__all__ = [
    "DEFAULT_WINDOW_DAYS",
    "WINDOW_SETTING",
    "ChangeSignals",
    "ChangeVerdictView",
    "Evidence",
    "SqlOutcomeStore",
    "Verdict",
    "decide_verdict",
]

logger = logging.getLogger(__name__)

VerdictName = Literal["worked", "failed", "pending", "unmeasured"]
#: Verdicts a later sweep may still change.
_OPEN: tuple[str, ...] = ("pending", "unmeasured")
DEFAULT_WINDOW_DAYS = 7
#: The project setting that overrides the window, in days.
WINDOW_SETTING = "outcome_window_days"


class Evidence(BaseModel):
    """One signal a verdict rests on."""

    signal: str
    at: datetime | None = None
    #: The deployment, incident or reverting pull request it refers to.
    ref: str | None = None


class Verdict(BaseModel):
    verdict: VerdictName
    evidence: list[Evidence]


class PastVerdict(BaseModel):
    verdict: VerdictName
    decided_at: datetime
    evidence: list[Evidence]


class ChangeVerdictView(BaseModel):
    """A change's current verdict, as the API serves it."""

    change_id: UUID
    repo_full_name: str
    pr_number: int
    landed_at: datetime
    verdict: VerdictName
    decided_at: datetime
    evidence: list[Evidence]
    history: list[PastVerdict]


@dataclass(frozen=True)
class ChangeSignals:
    """What happened to one change after it shipped."""

    #: When its first deployment to the target environment finished.
    deployed_at: datetime | None
    deployment_id: UUID | None = None
    health_checked: bool = False
    health_passed: bool = False
    rolled_back_at: datetime | None = None
    reverted_at: datetime | None = None
    reverted_by_pr: int | None = None
    #: Incidents attributed to the deployment: (id, detected).
    incidents: Sequence[tuple[UUID, datetime]] = ()


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def decide_verdict(s: ChangeSignals, *, now: datetime, window: timedelta) -> Verdict:
    """The verdict on a change with signals ``s`` at ``now``."""
    if s.deployed_at is None:
        return Verdict(verdict="unmeasured", evidence=[Evidence(signal="no_deployment")])
    now, start = _utc(now), _utc(s.deployed_at)
    closes = start + window
    deployment = str(s.deployment_id) if s.deployment_id else None

    def inside(at: datetime | None) -> bool:
        return at is not None and start <= _utc(at) <= min(closes, now)

    failures = []
    if inside(s.rolled_back_at):
        failures.append(Evidence(signal="rolled_back", at=s.rolled_back_at, ref=deployment))
    if inside(s.reverted_at):
        pr = f"#{s.reverted_by_pr}" if s.reverted_by_pr is not None else None
        failures.append(Evidence(signal="reverted", at=s.reverted_at, ref=pr))
    failures += [
        Evidence(signal="incident", at=at, ref=str(incident))
        for incident, at in s.incidents
        if inside(at)
    ]
    if failures:
        return Verdict(verdict="failed", evidence=failures)
    if now < closes:
        return Verdict(verdict="pending", evidence=[Evidence(signal="window_open", at=closes)])
    if not s.health_checked:
        return Verdict(verdict="unmeasured", evidence=[Evidence(signal="no_health_check")])
    if not s.health_passed:
        evidence = [Evidence(signal="health_not_passed", ref=deployment)]
        return Verdict(verdict="unmeasured", evidence=evidence)
    return Verdict(
        verdict="worked",
        evidence=[
            Evidence(signal="health_passed", ref=deployment),
            Evidence(signal="window_closed", at=closes),
        ],
    )


def window_for(settings: dict[str, Any] | None) -> timedelta:
    """The observation window a project's settings give, or the default."""
    days = (settings or {}).get(WINDOW_SETTING)
    if isinstance(days, bool) or not isinstance(days, int | float) or days <= 0:
        days = DEFAULT_WINDOW_DAYS
    return timedelta(days=days)


class SqlOutcomeStore:
    """Workspace-scoped verdicts over ``change_outcome``, ``deployment`` and ``incident``."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def sweep(self, *, now: datetime | None = None) -> int:
        """Decide every open verdict in every workspace; returns how many changed.

        Idempotent: an unchanged verdict writes nothing. A store error in one
        workspace is logged and leaves its previous verdicts in place.
        """
        from sqlalchemy import select
        from sqlalchemy.exc import SQLAlchemyError

        from scf_db.models import ChangeOutcome
        from scf_db.models.factory_metrics import CHANGE_LANDED

        now = _utc(now) if now is not None else datetime.now(UTC)
        with self._session_factory() as session:
            workspaces = list(
                session.scalars(
                    select(ChangeOutcome.workspace_id)
                    .where(ChangeOutcome.outcome == CHANGE_LANDED)
                    .distinct()
                )
            )
        changed = 0
        for workspace_id in workspaces:
            try:
                changed += self.sweep_workspace(workspace_id, now=now)
            except SQLAlchemyError:
                logger.exception("could not decide outcome verdicts in workspace %s", workspace_id)
        return changed

    def sweep_workspace(self, workspace_id: UUID, *, now: datetime) -> int:
        from sqlalchemy import String, and_, cast, or_, select

        from scf_db.models import ChangeOutcome, ChangeVerdict
        from scf_db.models.factory_metrics import CHANGE_LANDED

        with self._session_factory() as session:
            # shortcut: an unmeasured change is decided again on every pass; bound it by
            # landing age if a workspace collects many never-deployed changes.
            rows = list(
                session.execute(
                    select(ChangeOutcome, ChangeVerdict)
                    .outerjoin(ChangeVerdict, ChangeVerdict.change_outcome_id == ChangeOutcome.id)
                    .where(
                        ChangeOutcome.workspace_id == workspace_id,
                        ChangeOutcome.outcome == CHANGE_LANDED,
                        or_(
                            ChangeVerdict.id.is_(None),
                            ChangeVerdict.verdict.in_(_OPEN),
                            # An incident can be unlinked, so a verdict it failed is
                            # decided again (#483); only a signal name is quoted "incident".
                            and_(
                                ChangeVerdict.verdict == "failed",
                                cast(ChangeVerdict.evidence, String).contains('"incident"'),
                            ),
                        ),
                    )
                ).tuples()
            )
            if not rows:
                return 0
            signals = self.signals(session, workspace_id, [c for c, _ in rows])
            changed = 0
            for change, current in rows:
                found, window = signals[change.id]
                decided = decide_verdict(found, now=now, window=window)
                changed += _record(session, change, current, decided, now)
            session.commit()
        return changed

    def signals(
        self, session: Session, workspace_id: UUID, changes: Sequence[ChangeOutcome]
    ) -> dict[UUID, tuple[ChangeSignals, timedelta]]:
        """Each change's signals and observation window, by change id."""
        from sqlalchemy import select

        from scf_db.models import Project
        from scf_db.models.deployment import Deployment, Environment
        from scf_db.models.enums import DeploymentKind, DeploymentState
        from scf_db.models.planning import Incident
        from scf_obs.analytics.lead_time import delivering_deployments

        shipped = (DeploymentState.SUCCEEDED, DeploymentState.ROLLED_BACK)
        delivered = delivering_deployments(session, workspace_id, changes, states=shipped)
        ids = [d.id for d in delivered.values()]
        rolled_back: dict[UUID | None, datetime | None] = {}
        for parent, at in session.execute(
            select(Deployment.rollback_of, Deployment.finished_at)
            .where(
                Deployment.workspace_id == workspace_id,
                Deployment.kind == DeploymentKind.ROLLBACK,
                Deployment.state == DeploymentState.SUCCEEDED,
                Deployment.rollback_of.in_(ids),
                Deployment.finished_at.is_not(None),
            )
            .order_by(Deployment.finished_at.desc())
        ):
            rolled_back[parent] = at  # the earliest wins: rows come latest first
        incidents: dict[UUID | None, list[tuple[UUID, datetime]]] = {}
        for deployment_id, incident_id, detected, created in session.execute(
            select(Incident.deployment_id, Incident.id, Incident.detected_at, Incident.created_at)
            .where(Incident.workspace_id == workspace_id, Incident.deployment_id.in_(ids))
            .order_by(Incident.id)  # the evidence compares equal from one sweep to the next
        ):
            incidents.setdefault(deployment_id, []).append((incident_id, detected or created))
        checks: dict[UUID, dict[str, Any]] = dict(
            session.execute(
                select(Environment.id, Environment.health_check).where(
                    Environment.id.in_({d.environment_id for d in delivered.values()})
                )
            )
            .tuples()
            .all()
        )
        settings: dict[UUID, dict[str, Any]] = dict(
            session.execute(
                select(Project.id, Project.settings).where(
                    Project.workspace_id == workspace_id,
                    Project.id.in_({d.project_id for d in delivered.values()}),
                )
            )
            .tuples()
            .all()
        )

        out: dict[UUID, tuple[ChangeSignals, timedelta]] = {}
        for c in changes:
            d = delivered.get(c.id)
            if d is None:
                out[c.id] = (ChangeSignals(deployed_at=None), window_for(None))
                continue
            auto = d.state == DeploymentState.ROLLED_BACK
            check = checks.get(d.environment_id) or {}
            out[c.id] = (
                ChangeSignals(
                    deployed_at=d.finished_at,
                    deployment_id=d.id,
                    health_checked=check.get("kind", "none") != "none",
                    health_passed=d.health_status == "passing",
                    rolled_back_at=d.finished_at if auto else rolled_back.get(d.id),
                    reverted_at=c.reverted_at,
                    reverted_by_pr=c.reverted_by_pr_number,
                    incidents=incidents.get(d.id, []),
                ),
                window_for(settings.get(d.project_id)),
            )
        return out

    def recent(self, *, workspace_id: UUID, limit: int = 10) -> list[ChangeVerdictView]:
        """The current verdicts of the ``limit`` most recently landed changes, newest first."""
        from sqlalchemy import select

        from scf_db.models import ChangeOutcome, ChangeVerdict

        with self._session_factory() as session:
            rows = session.execute(
                select(ChangeVerdict, ChangeOutcome)
                .join(ChangeOutcome, ChangeOutcome.id == ChangeVerdict.change_outcome_id)
                .where(
                    ChangeVerdict.workspace_id == workspace_id,
                    ChangeOutcome.workspace_id == workspace_id,
                )
                .order_by(ChangeOutcome.outcome_at.desc())
                .limit(limit)
            ).tuples()
            return [
                ChangeVerdictView.model_validate(
                    {
                        "change_id": c.id,
                        "repo_full_name": c.repo_full_name,
                        "pr_number": c.pr_number,
                        "landed_at": _utc(c.outcome_at),
                        "verdict": v.verdict,
                        "decided_at": _utc(v.decided_at),
                        "evidence": v.evidence,
                        "history": v.history,
                    }
                )
                for v, c in rows
            ]


def _record(
    session: Session,
    change: ChangeOutcome,
    current: ChangeVerdict | None,
    decided: Verdict,
    now: datetime,
) -> bool:
    """Write ``decided`` as ``change``'s verdict; ``False`` when it and its evidence stand."""
    from scf_db.models import ChangeVerdict

    evidence = [e.model_dump(mode="json") for e in decided.evidence]
    if current is None:
        session.add(
            ChangeVerdict(
                workspace_id=change.workspace_id,
                change_outcome_id=change.id,
                verdict=decided.verdict,
                decided_at=now,
                evidence=evidence,
                history=[],
            )
        )
        return True
    if current.verdict == decided.verdict and current.evidence == evidence:
        return False
    past = {
        "verdict": current.verdict,
        "decided_at": _utc(current.decided_at).isoformat(),
        "evidence": current.evidence,
    }
    current.history = [*current.history, past]
    current.verdict, current.decided_at, current.evidence = decided.verdict, now, evidence
    return True
