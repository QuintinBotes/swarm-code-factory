"""Incident router (F17) — the incident-workflow surface over HTTP.

Serves declare/list/get/timeline/event/remediation/postmortem. Handlers delegate
to a process-wide per-workspace :class:`IncidentService` (Phase-1 in-memory; the
DB-backed implementation swaps in behind the same dependency). Tenant isolation
is per-workspace (a foreign id is 404, no existence leak). RBAC: reads need READ
(any role); declaring an incident and driving FSM events need WRITE (member /
admin) — so the read-only ``viewer`` and the ``agent-runner`` (which lacks WRITE)
can never approve a remediation, preserving the human-in-the-loop guarantee.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal, get_current_principal
from scf_api.realtime.broadcaster import Broadcaster, emit_event, get_broadcaster
from scf_api.routers._rbac import require_permission
from scf_api.schemas.incidents import (
    DeploymentLinkRequest,
    IncidentDeclareRequest,
    IncidentDetailView,
    IncidentEventRequest,
    IncidentEventView,
    IncidentView,
    PostmortemView,
    ProposeRemediationRequest,
    RemediationPlanView,
    RemediationStepView,
)
from scf_api.services.incident_service import IncidentRecord, IncidentService
from scf_board.incidents.errors import (
    BlastRadiusExceeded,
    IncidentNotFound,
)
from scf_contracts import RealtimeEvent, RealtimeEventType
from scf_db.base import in_workspace
from scf_db.models import Project, RepositoryConnection, User
from scf_db.models import enums as db_enums
from scf_db.models.deployment import Deployment
from scf_db.models.planning import Incident
from scf_obs.analytics.incidents import IncidentReliabilityMetrics
from scf_workflow import InvalidTransitionError

router = APIRouter(
    prefix="/incidents",
    tags=["incidents"],
    dependencies=[Depends(get_current_principal)],
)

ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]
WriterDep = Annotated[Principal, Depends(require_permission(Permission.WRITE))]


# --------------------------------------------------------------------------- #
# Per-workspace service registry                                               #
# --------------------------------------------------------------------------- #


class IncidentServiceRegistry:
    """Vends an :class:`IncidentService` per workspace (tenant isolation)."""

    def __init__(self) -> None:
        self._services: dict[uuid.UUID, IncidentService] = {}

    def for_workspace(self, workspace_id: uuid.UUID) -> IncidentService:
        service = self._services.get(workspace_id)
        if service is None:
            service = IncidentService()
            self._services[workspace_id] = service
        return service


@lru_cache(maxsize=1)
def _incident_registry_singleton() -> IncidentServiceRegistry:
    return IncidentServiceRegistry()


def get_incident_registry() -> IncidentServiceRegistry:
    """Return the process-wide incident registry (override in tests via DI)."""
    return _incident_registry_singleton()


def get_incident_service(
    principal: Annotated[Principal, Depends(get_current_principal)],
    registry: Annotated[IncidentServiceRegistry, Depends(get_incident_registry)],
) -> IncidentService:
    """Return the incident service scoped to the caller's workspace."""
    return registry.for_workspace(principal.workspace_id)


ServiceDep = Annotated[IncidentService, Depends(get_incident_service)]

# RT-2: fan incident lifecycle changes out to the workspace's live ``/ws`` sockets.
BroadcasterDep = Annotated[Broadcaster, Depends(get_broadcaster)]


def _incident_event(
    principal: Principal, record: IncidentRecord, event_type: RealtimeEventType
) -> RealtimeEvent:
    """Build the realtime envelope for an incident lifecycle change."""
    return RealtimeEvent(
        type=event_type,
        workspace_id=principal.workspace_id,
        incident_id=record.id,
        payload={"state": record.state.value, "lifecycle_state": record.lifecycle_state},
    )


# --------------------------------------------------------------------------- #
# Error mapping + serialization                                               #
# --------------------------------------------------------------------------- #


@contextmanager
def _incident_errors() -> Iterator[None]:
    try:
        yield
    except IncidentNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except BlastRadiusExceeded as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": str(exc), "offending_step_ids": exc.offending_step_ids},
        ) from exc
    except InvalidTransitionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


def _plan_view(service: IncidentService, record: IncidentRecord) -> RemediationPlanView | None:
    plan = record.plans[-1] if record.plans else None
    if plan is None:
        return None
    steps = [
        RemediationStepView(
            id=s.id,
            order=s.order,
            title=s.title,
            action=s.action,
            blast_radius=s.blast_radius,
            rationale=s.rationale,
            status=s.status,
            blocked=s.id in plan.offending_step_ids,
        )
        for s in plan.steps
    ]
    return RemediationPlanView(
        id=plan.id,
        incident_id=record.id,
        attempt=plan.attempt,
        max_blast_radius=plan.max_blast_radius,
        status=plan.status,
        steps=steps,
        offending_step_ids=plan.offending_step_ids,
    )


def _view(service: IncidentService, record: IncidentRecord) -> IncidentView:
    return IncidentView(
        id=record.id,
        key=record.key,
        project_id=record.project_id,
        title=record.title,
        description=record.description,
        severity=record.severity,
        state=record.state,
        lifecycle_state=record.lifecycle_state,
        source=record.source,
        dedup_key=record.dedup_key,
        commander_id=record.commander_id,
        blast_radius=record.blast_radius,
        impact_summary=record.impact_summary,
        created_at=record.created_at,
        detected_at=record.detected_at,
        acknowledged_at=record.acknowledged_at,
        resolved_at=record.resolved_at,
        deployment_id=record.deployment_id,
        deployment_inferred=record.deployment_inferred,
        allowed_events=service.allowed_events(record),
    )


def _detail(service: IncidentService, record: IncidentRecord) -> IncidentDetailView:
    base = _view(service, record).model_dump()
    return IncidentDetailView(
        **base,
        remediation_plan=_plan_view(service, record),
        event_count=len(record.events),
    )


def require_own_project(session: Session, project_id: uuid.UUID, workspace_id: uuid.UUID) -> None:
    """An incident's project is the caller's: another workspace's is refused as none."""
    if in_workspace(session, Project, project_id, workspace_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="project not found")


def _own_repository(session: Session, repo_id: str, workspace_id: uuid.UUID) -> bool:
    """``repo_id`` names one of the caller's repository connections, by id or by repo."""
    try:
        if in_workspace(session, RepositoryConnection, uuid.UUID(repo_id), workspace_id):
            return True
    except ValueError:
        pass
    found = session.scalar(
        select(RepositoryConnection.id).where(
            RepositoryConnection.workspace_id == workspace_id,
            RepositoryConnection.repo_id == repo_id,
        )
    )
    return found is not None


def require_own_deployment(
    session: Session, deployment_id: uuid.UUID, workspace_id: uuid.UUID
) -> None:
    """A named deployment is the caller's: another workspace's is refused as none (#483)."""
    if in_workspace(session, Deployment, deployment_id, workspace_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="deployment not found")


def infer_deployment(
    session: Session,
    workspace_id: uuid.UUID,
    project_id: uuid.UUID,
    service: str | None,
    environment: str | None,
) -> uuid.UUID | None:
    """The environment's latest succeeded deployment of ``service`` (its repository)."""
    if not service or not environment:
        return None
    return session.scalar(
        select(Deployment.id)
        .where(
            Deployment.workspace_id == workspace_id,
            Deployment.project_id == project_id,
            Deployment.repo_id == service,
            Deployment.environment_name == environment,
            Deployment.state == db_enums.DeploymentState.SUCCEEDED,
            Deployment.finished_at.is_not(None),
        )
        .order_by(Deployment.finished_at.desc())
        .limit(1)
    )


def store_deployment_link(
    session: Session, workspace_id: uuid.UUID, record: IncidentRecord
) -> None:
    """Write the incident's deployment link to its ``incident`` row, which the sweep reads."""
    row = session.get(Incident, record.id)
    if row is None:
        if record.deployment_id is None:
            return
        # shortcut: incidents live in the in-memory service, so this row holds the incident
        # only as it was when linked; store every change once incidents are persisted.
        row = Incident(
            id=record.id,
            workspace_id=workspace_id,
            project_id=record.project_id,
            # The in-memory key restarts with the process, so the row's key adds the id.
            key=f"{record.key}:{record.id.hex}",
            title=record.title[:512],
            description=record.description,
            severity=db_enums.IncidentSeverity(record.severity.value),
            state=db_enums.IncidentState(record.state.value),
            lifecycle_state=record.lifecycle_state,
            source=record.source,
            detected_at=record.detected_at,
            acknowledged_at=record.acknowledged_at,
        )
        session.add(row)
    row.deployment_id, row.deployment_inferred = record.deployment_id, record.deployment_inferred
    session.commit()


# --------------------------------------------------------------------------- #
# Routes                                                                      #
# --------------------------------------------------------------------------- #


@router.post("", response_model=IncidentView, status_code=status.HTTP_201_CREATED)
async def declare_incident(
    service: ServiceDep,
    principal: WriterDep,
    broadcaster: BroadcasterDep,
    body: IncidentDeclareRequest,
    session: DbSession,
) -> IncidentView:
    """Declare a manual incident (FSM starts at ``incident_created``)."""
    ws = principal.workspace_id
    require_own_project(session, body.project_id, ws)
    if body.commander_id is not None and in_workspace(session, User, body.commander_id, ws) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="commander not found")
    if body.repo_id is not None and not _own_repository(session, body.repo_id, ws):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="repository not found")
    if body.deployment_id is not None:
        require_own_deployment(session, body.deployment_id, ws)
    record = service.declare(
        project_id=body.project_id,
        title=body.title,
        severity=body.severity,
        description=body.description,
        repo_id=body.repo_id,
        commander_id=body.commander_id,
        actor=f"user:{principal.user_id}",
    )
    if body.deployment_id is not None:
        service.link_deployment(record.id, body.deployment_id, actor=f"user:{principal.user_id}")
        store_deployment_link(session, ws, record)
    await emit_event(
        broadcaster, _incident_event(principal, record, RealtimeEventType.INCIDENT_CREATED)
    )
    return _view(service, record)


@router.get("", response_model=list[IncidentView])
def list_incidents(
    service: ServiceDep,
    principal: ReaderDep,
    project_id: Annotated[uuid.UUID | None, Query()] = None,
    state: Annotated[str | None, Query()] = None,
    severity: Annotated[str | None, Query()] = None,
) -> list[IncidentView]:
    from scf_contracts.enums import IncidentSeverity

    sev = IncidentSeverity(severity) if severity else None
    records = service.list(project_id=project_id, state=state, severity=sev)
    return [_view(service, r) for r in records]


@router.get(
    "/reliability",
    response_model=IncidentReliabilityMetrics,
    summary="MTTA/MTTR/remediation-accept-rate over this workspace's incidents (F40).",
)
def incident_reliability(
    service: ServiceDep,
    principal: ReaderDep,
    project_id: Annotated[uuid.UUID | None, Query()] = None,
) -> IncidentReliabilityMetrics:
    del principal  # READ-gated; the service is already workspace-scoped
    return service.reliability_metrics(project_id=project_id)


@router.get("/{incident_id}", response_model=IncidentDetailView)
def get_incident(
    service: ServiceDep, principal: ReaderDep, incident_id: uuid.UUID
) -> IncidentDetailView:
    with _incident_errors():
        return _detail(service, service.get(incident_id))


@router.get("/{incident_id}/timeline", response_model=list[IncidentEventView])
def incident_timeline(
    service: ServiceDep, principal: ReaderDep, incident_id: uuid.UUID
) -> list[IncidentEventView]:
    with _incident_errors():
        events = service.timeline(incident_id)
    return [
        IncidentEventView(
            id=ev.id,
            incident_id=incident_id,
            sequence=ev.sequence,
            kind=ev.kind,
            actor=ev.actor,
            summary=ev.summary,
            data=ev.data,
            created_at=ev.created_at,
        )
        for ev in events
    ]


@router.post("/{incident_id}/events", response_model=IncidentDetailView)
async def send_incident_event(
    service: ServiceDep,
    principal: WriterDep,
    broadcaster: BroadcasterDep,
    incident_id: uuid.UUID,
    body: IncidentEventRequest,
) -> IncidentDetailView:
    """Drive the incident FSM with an event (WRITE-gated: human-in-the-loop)."""
    with _incident_errors():
        record = service.send_event(
            incident_id,
            body.event,
            actor=f"user:{principal.user_id}",
            context=body.context,
            note=body.note,
        )
    await emit_event(
        broadcaster, _incident_event(principal, record, RealtimeEventType.INCIDENT_STATE_CHANGED)
    )
    return _detail(service, record)


@router.put("/{incident_id}/deployment", response_model=IncidentView)
def link_incident_deployment(
    service: ServiceDep,
    principal: WriterDep,
    incident_id: uuid.UUID,
    body: DeploymentLinkRequest,
    session: DbSession,
) -> IncidentView:
    """Attribute the incident to a deployment, or remove the link with ``null`` (#483).

    The next outcome sweep re-decides the verdict of the change it reaches.
    """
    with _incident_errors():
        service.get(incident_id)
    if body.deployment_id is not None:
        require_own_deployment(session, body.deployment_id, principal.workspace_id)
    record = service.link_deployment(
        incident_id, body.deployment_id, actor=f"user:{principal.user_id}"
    )
    store_deployment_link(session, principal.workspace_id, record)
    return _view(service, record)


@router.post("/{incident_id}/remediation", response_model=RemediationPlanView)
def propose_remediation(
    service: ServiceDep,
    principal: WriterDep,
    incident_id: uuid.UUID,
    body: ProposeRemediationRequest,
) -> RemediationPlanView:
    """Propose a remediation runbook (validated against the blast-radius posture)."""
    with _incident_errors():
        service.propose_remediation(
            incident_id, steps=body.steps, actor=f"user:{principal.user_id}"
        )
        plan = _plan_view(service, service.get(incident_id))
    assert plan is not None
    return plan


@router.get("/{incident_id}/remediation", response_model=RemediationPlanView)
def get_remediation_plan(
    service: ServiceDep, principal: ReaderDep, incident_id: uuid.UUID
) -> RemediationPlanView:
    with _incident_errors():
        record = service.get(incident_id)
    plan = _plan_view(service, record)
    if plan is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no remediation plan")
    return plan


@router.get("/{incident_id}/postmortem", response_model=PostmortemView)
def get_postmortem(
    service: ServiceDep, principal: ReaderDep, incident_id: uuid.UUID
) -> PostmortemView:
    with _incident_errors():
        record = service.get(incident_id)
    if record.postmortem is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no postmortem")
    from scf_board.incidents import render_postmortem_md

    return PostmortemView(
        id=record.id,
        incident_id=record.id,
        status=record.postmortem_status,
        content_md=render_postmortem_md(record.postmortem),
        root_cause=record.postmortem.root_cause,
        action_item_task_keys=record.action_item_task_keys,
    )


@router.post("/{incident_id}/postmortem/publish", response_model=PostmortemView)
def publish_postmortem(
    service: ServiceDep, principal: WriterDep, incident_id: uuid.UUID
) -> PostmortemView:
    with _incident_errors():
        record = service.publish_postmortem(incident_id)
    from scf_board.incidents import render_postmortem_md

    assert record.postmortem is not None
    return PostmortemView(
        id=record.id,
        incident_id=record.id,
        status=record.postmortem_status,
        content_md=render_postmortem_md(record.postmortem),
        root_cause=record.postmortem.root_cause,
        action_item_task_keys=record.action_item_task_keys,
    )


__all__ = [
    "IncidentServiceRegistry",
    "get_incident_registry",
    "get_incident_service",
    "router",
]
