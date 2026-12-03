"""Commit-to-production lead time for each delivered change (spec 010 FR-009 to FR-012, #227).

A change is a landed ``change_outcome`` (#196). Its lead time runs from when its first
commit was authored to when its first successful deployment to the target environment
(the last stage of its pipeline) finished. A deployment delivers the change when it
names the change's run or the commit its merge made.

Waiting is the part of that time forge recorded the change as queued: an approval gate
of its run from request to decision, landing to the deployment's request, and the
deployment's request to its start. Overlaps count once. Active is the rest, so the two
sum to the total. A change missing a time is unmeasured: counted, and left out of every
aggregate. Nothing here names a person.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import BaseModel

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from scf_db.models import ChangeOutcome
    from scf_db.models.deployment import Deployment

__all__ = [
    "ChangeLeadTime",
    "ChangeTimeline",
    "LeadTimeReport",
    "SqlLeadTimeReader",
    "change_lead_time",
    "compute_lead_time",
    "delivering_deployments",
]

Unmeasured = Literal["no_first_commit", "not_landed", "not_deployed"]


@dataclass(frozen=True)
class ChangeTimeline:
    """What forge recorded about one delivered change."""

    change_id: UUID
    repo_full_name: str
    pr_number: int
    first_commit_at: datetime | None
    landed_at: datetime | None
    deployment_requested_at: datetime | None = None
    deployment_started_at: datetime | None = None
    deployed_at: datetime | None = None
    #: Approval gates of the change's run: (requested, decided).
    approval_waits: Sequence[tuple[datetime, datetime]] = ()
    #: The project of the delivering deployment.
    project_id: UUID | None = None


class ChangeLeadTime(BaseModel):
    """One change's lead time, or why it is unmeasured."""

    change_id: UUID
    repo_full_name: str
    pr_number: int
    first_commit_at: datetime | None
    landed_at: datetime | None
    deployed_at: datetime | None
    lead_time_seconds: float | None = None
    waiting_seconds: float | None = None
    active_seconds: float | None = None
    unmeasured: Unmeasured | None = None


class LeadTimeReport(BaseModel):
    """Mean lead time of the measured changes, split into waiting and active."""

    measured: int = 0
    unmeasured: int = 0
    lead_time_seconds: float | None = None
    waiting_seconds: float | None = None
    active_seconds: float | None = None
    changes: list[ChangeLeadTime] = []


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _covered(intervals: Iterable[tuple[datetime, datetime]], lo: datetime, hi: datetime) -> float:
    """Seconds of ``[lo, hi]`` that ``intervals`` cover, each moment once."""
    total, reached = 0.0, lo
    for start, end in sorted((max(_utc(s), lo), min(_utc(e), hi)) for s, e in intervals):
        start = max(start, reached)
        if end > start:
            total += (end - start).total_seconds()
            reached = end
    return total


def change_lead_time(t: ChangeTimeline) -> ChangeLeadTime:
    """``t``'s lead time: deployment finished minus first commit, waiting and active apart."""
    out = ChangeLeadTime(
        change_id=t.change_id,
        repo_full_name=t.repo_full_name,
        pr_number=t.pr_number,
        first_commit_at=t.first_commit_at,
        landed_at=t.landed_at,
        deployed_at=t.deployed_at,
    )
    if t.first_commit_at is None:
        return out.model_copy(update={"unmeasured": "no_first_commit"})
    if t.landed_at is None:
        return out.model_copy(update={"unmeasured": "not_landed"})
    if t.deployed_at is None:
        return out.model_copy(update={"unmeasured": "not_deployed"})
    lo, hi = _utc(t.first_commit_at), _utc(t.deployed_at)
    total = max((hi - lo).total_seconds(), 0.0)
    queued = list(t.approval_waits)
    if t.deployment_requested_at is not None:
        queued.append((t.landed_at, t.deployment_requested_at))
        if t.deployment_started_at is not None:
            queued.append((t.deployment_requested_at, t.deployment_started_at))
    waiting = _covered(queued, lo, hi)
    return out.model_copy(
        update={
            "lead_time_seconds": total,
            "waiting_seconds": waiting,
            "active_seconds": total - waiting,
        }
    )


def compute_lead_time(timelines: Iterable[ChangeTimeline]) -> LeadTimeReport:
    """Every change's lead time and the mean over the measured ones."""
    changes = [change_lead_time(t) for t in timelines]
    measured = [c for c in changes if c.unmeasured is None]

    def mean(values: list[float | None]) -> float | None:
        known = [v for v in values if v is not None]
        return sum(known) / len(known) if known else None

    return LeadTimeReport(
        measured=len(measured),
        unmeasured=len(changes) - len(measured),
        lead_time_seconds=mean([c.lead_time_seconds for c in measured]),
        waiting_seconds=mean([c.waiting_seconds for c in measured]),
        active_seconds=mean([c.active_seconds for c in measured]),
        changes=changes,
    )


def delivering_deployments(
    session: Session,
    workspace_id: UUID,
    changes: Sequence[ChangeOutcome],
    *,
    states: Sequence[str],
) -> dict[UUID, Deployment]:
    """Each change's first deployment in ``states`` to its target environment, by change id.

    The target environment is the last stage of a pipeline. A deployment delivers a
    change when it names the change's run or the commit its merge made. Rollbacks
    deliver nothing.
    """
    from sqlalchemy import or_, select

    from scf_db.models.deployment import Deployment, Environment
    from scf_db.models.enums import DeploymentKind

    last: dict[UUID, tuple[int, UUID]] = {}
    for env_id, pipeline_id, rank in session.execute(
        select(Environment.id, Environment.pipeline_id, Environment.rank).where(
            Environment.workspace_id == workspace_id
        )
    ):
        if pipeline_id not in last or rank > last[pipeline_id][0]:
            last[pipeline_id] = (rank, env_id)
    names = [Deployment.agent_run_id.in_([c.agent_run_id for c in changes])]
    shas = [c.merge_commit_sha for c in changes if c.merge_commit_sha]
    if shas:
        names.append(Deployment.commit_sha.in_(shas))
    deployments = list(
        session.scalars(
            select(Deployment)
            .where(
                Deployment.workspace_id == workspace_id,
                Deployment.environment_id.in_([e for _, e in last.values()]),
                Deployment.state.in_(list(states)),
                Deployment.kind != DeploymentKind.ROLLBACK,
                Deployment.finished_at.is_not(None),
                or_(*names),
            )
            .order_by(Deployment.finished_at)
        )
    )
    delivered: dict[UUID, Deployment] = {}
    for c in changes:
        for d in deployments:
            if d.agent_run_id == c.agent_run_id or (
                c.merge_commit_sha and d.commit_sha == c.merge_commit_sha
            ):
                delivered[c.id] = d
                break
    return delivered


class SqlLeadTimeReader:
    """Workspace-scoped change timelines over ``change_outcome``, ``deployment`` and
    ``approval_request``."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def report(
        self,
        *,
        workspace_id: UUID,
        project_id: UUID | None = None,
        frm: datetime | None = None,
        to: datetime | None = None,
    ) -> LeadTimeReport:
        return compute_lead_time(
            self.timelines(workspace_id=workspace_id, project_id=project_id, frm=frm, to=to)
        )

    def timelines(
        self,
        *,
        workspace_id: UUID,
        project_id: UUID | None = None,
        frm: datetime | None = None,
        to: datetime | None = None,
    ) -> list[ChangeTimeline]:
        """Changes that landed in ``[frm, to)``; with ``project_id``, only those it delivered."""
        from sqlalchemy import or_, select

        from scf_db.models import AgentRun, ApprovalRequest, ChangeOutcome
        from scf_db.models.enums import DeploymentState
        from scf_db.models.factory_metrics import CHANGE_LANDED

        with self._session_factory() as session:
            stmt = select(ChangeOutcome).where(
                ChangeOutcome.workspace_id == workspace_id, ChangeOutcome.outcome == CHANGE_LANDED
            )
            if frm is not None:
                stmt = stmt.where(ChangeOutcome.outcome_at >= frm)
            if to is not None:
                stmt = stmt.where(ChangeOutcome.outcome_at < to)
            changes = list(session.scalars(stmt))
            if not changes:
                return []
            run_ids = [c.agent_run_id for c in changes]
            delivered_by = delivering_deployments(
                session, workspace_id, changes, states=(DeploymentState.SUCCEEDED,)
            )

            flow_of = dict(
                session.execute(
                    select(AgentRun.id, AgentRun.workflow_run_id).where(AgentRun.id.in_(run_ids))
                ).all()
            )
            flows = [f for f in flow_of.values() if f is not None]
            gate_of = [ApprovalRequest.agent_run_id.in_(run_ids)]
            if flows:
                gate_of.append(ApprovalRequest.workflow_run_id.in_(flows))
            gates = list(
                session.execute(
                    select(
                        ApprovalRequest.agent_run_id,
                        ApprovalRequest.workflow_run_id,
                        ApprovalRequest.created_at,
                        ApprovalRequest.decided_at,
                    ).where(
                        ApprovalRequest.workspace_id == workspace_id,
                        ApprovalRequest.decided_at.is_not(None),
                        or_(*gate_of),
                    )
                )
            )

        timelines = []
        for c in changes:
            flow = flow_of.get(c.agent_run_id)
            delivered = delivered_by.get(c.id)
            timeline = ChangeTimeline(
                change_id=c.id,
                repo_full_name=c.repo_full_name,
                pr_number=c.pr_number,
                first_commit_at=c.first_commit_at,
                landed_at=c.outcome_at,
                approval_waits=[
                    (requested, decided)
                    for run, wf, requested, decided in gates
                    if decided is not None
                    and (run == c.agent_run_id or (flow is not None and wf == flow))
                ],
            )
            if delivered is not None:
                timeline = replace(
                    timeline,
                    deployment_requested_at=delivered.requested_at,
                    deployment_started_at=delivered.started_at,
                    deployed_at=delivered.finished_at,
                    project_id=delivered.project_id,
                )
            timelines.append(timeline)
        return [t for t in timelines if project_id is None or t.project_id == project_id]
