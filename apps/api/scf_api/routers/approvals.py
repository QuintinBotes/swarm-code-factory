"""F36 unified approvals router — the generic, gate-agnostic REST surface.

One inbox + one decision path for every gate type (``spec | plan | pr | deploy
| incident_remediation | policy_override``):

* ``GET  /approvals``                        — inbox (status/gate/project/run/mine filters)
* ``GET  /approvals/count``                  — pending-count nav badge
* ``GET  /approvals/{id}``                   — one gate
* ``GET  /approvals/{id}/context``           — the nine "must-show" items
* ``GET  /approvals/{id}/decisions``         — per-approver decision trail
* ``POST /approvals/{id}/decision``          — approve / reject / request changes / escalate
* ``POST /approvals``                        — open a gate (producers / synthetic triggers)
* ``GET|PUT /approvals/settings``            — workspace approval settings (PUT: admin)

Authorization for DECISIONS lives in exactly one place — the domain
:class:`ApprovalAuthorizer` inside ``ApprovalService.resolve`` — so agents,
viewers, and under-privileged members receive the same ``403`` (with a
``reason``) on every surface. Cross-workspace ids map to ``404`` (no existence
leak); already-resolved gates and duplicate votes map to ``409``.

The Phase-2 ``/approval/*`` router (in-memory pr-era queue) remains mounted
for backward compatibility; this router supersedes it for all new gates.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal, get_current_principal
from scf_api.realtime import approval_events
from scf_api.realtime.broadcaster import Broadcaster, emit_event, get_broadcaster
from scf_api.routers._rbac import require_permission
from scf_api.routers.board import BoardServiceDep
from scf_api.schemas.approvals import (
    APPROVAL_SETTINGS,
    ApprovalCount,
    ApprovalSettings,
    CreateApprovalRequest,
)
from scf_api.services.approval_service import (
    approval_settings,
    get_approval_service,
    to_decider,
)
from scf_api.services.audit import SqlAuditWriter
from scf_api.services.automation_actions import AUTO_INTEGRATION_SUBJECT
from scf_api.services.held_out import ScenariosUndecided, ensure_scenarios_decided
from scf_api.services.spec_facts import SpecApproval, UnknownFactsError, spec_of_run
from scf_api.services.workflow_gate_hook import (
    APPROVED_EVENT_BY_GATE,
    STEP_SUBJECT,
    WORKFLOW_RUN_SUBJECT,
)
from scf_approval import (
    AlreadyResolvedError,
    ApprovalNotFoundError,
    ApprovalService,
    AuthorizationError,
    DuplicateDecisionError,
)
from scf_approval.models import (
    ApprovalAction,
    ApprovalContext,
    ApprovalDecisionRecord,
    ApprovalDecisionRequest,
    ApprovalRequest,
    ApprovalResolution,
    ApprovalSummary,
    ApprovalView,
    GateStatus,
    GateType,
)
from scf_approval.models import (
    Principal as ApprovalPrincipal,
)
from scf_board.exceptions import EntityNotFoundError
from scf_contracts import BoardService, UserRole
from scf_contracts.audit import AuditEvent
from scf_db.base import WorkspaceScopedModel, in_workspace
from scf_db.models import AgentRun, Project, WorkflowRun, Workspace

router = APIRouter(
    prefix="/approvals",
    tags=["approvals"],
    dependencies=[Depends(get_current_principal)],
)

# Reads require READ. Opening a gate is a WRITE (workflow effects / producers).
# The DECISION endpoint deliberately requires only READ at the router: the
# domain ApprovalAuthorizer is the single policy (agents/viewers get their 403
# from it, with a reason), so no surface can diverge from another.
ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]
WriterDep = Annotated[Principal, Depends(require_permission(Permission.WRITE))]
AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]

ServiceDep = Annotated[ApprovalService, Depends(get_approval_service)]

# RT-2 / spec L seam 4: fan approval events out to the workspace's live ``/ws`` sockets.
BroadcasterDep = Annotated[Broadcaster, Depends(get_broadcaster)]


def get_decider(principal: ReaderDep, session: DbSession) -> ApprovalPrincipal:
    """The caller as an approver, an API key bounded by its owner's current role."""
    return to_decider(principal, session)


DeciderDep = Annotated[ApprovalPrincipal, Depends(get_decider)]


class ContextChanged(Exception):
    """The gate no longer shows what the decision was made on (409)."""


def _not_found(approval_id: uuid.UUID) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail=f"no approval request {approval_id}"
    )


#: Records a gate may name (in a field, or as its subject), other than the board's tasks.
_RECORDS: dict[str, type[WorkspaceScopedModel]] = {
    "project": Project,
    "agent_run": AgentRun,
    "workflow_run": WorkflowRun,
}


def _require_own_records(
    body: CreateApprovalRequest, session: Session, board: BoardService, workspace_id: uuid.UUID
) -> None:
    """Every record the gate names is the caller's: another workspace's is refused as none.

    A subject of a type that names no record here (``changeset``, ``pr``) is not checked.
    """
    named = [
        ("project", body.project_id),
        ("task", body.task_id),
        ("agent_run", body.agent_run_id),
        ("workflow_run", body.workflow_run_id),
        (body.subject_type, body.subject_id),
    ]
    for kind, ref in named:
        if ref is None:
            continue
        if kind == "task":
            try:
                board.get_task(ref)
                continue
            except EntityNotFoundError:
                pass
        elif kind not in _RECORDS or in_workspace(session, _RECORDS[kind], ref, workspace_id):
            continue
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"no {kind} {ref}")


@router.post("", response_model=ApprovalRequest, status_code=status.HTTP_201_CREATED)
async def create_approval(
    service: ServiceDep,
    principal: WriterDep,
    broadcaster: BroadcasterDep,
    body: CreateApprovalRequest,
    session: DbSession,
    board: BoardServiceDep,
) -> ApprovalRequest:
    """Open a gate in the caller's workspace (idempotent while pending).

    Workflow-run gates are opened only by the workflow engines: their
    payload feeds the run's merge guard, so a caller-made one could assert
    signals (e.g. ``ci_status_green``) SCF never observed (spec K §4.7). So are
    a line's human-station (``step``) gates, whose outcome moves the line (#180).
    """
    engine_subjects = (WORKFLOW_RUN_SUBJECT, STEP_SUBJECT)
    if body.subject_type in engine_subjects and body.gate_type in APPROVED_EVENT_BY_GATE:
        # With or without workflow_run_id: the engine's idempotent open keys on
        # (subject, gate), so a caller-made request would be reused for the run.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{body.subject_type} gates are opened by the workflow engine",
        )
    if (
        body.gate_type is GateType.AUTOMATION_ACTION
        and body.subject_type != AUTO_INTEGRATION_SUBJECT
    ):
        # Approving one runs the action the automation executor stored for it (#191).
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="automation_action gates are opened by the automation executor",
        )
    _require_own_records(body, session, board, principal.workspace_id)
    request = await service.create(
        workspace_id=principal.workspace_id,
        gate_type=body.gate_type,
        subject_type=body.subject_type,
        subject_id=body.subject_id,
        workflow_run_id=body.workflow_run_id,
        agent_run_id=body.agent_run_id,
        task_id=body.task_id,
        project_id=body.project_id,
        # The caller raised it, so the authorizer can keep them from deciding it.
        requested_actor=(
            f"agent:{principal.user_id}"
            if principal.role is UserRole.AGENT_RUNNER
            else f"user:{principal.user_id}"
        ),
        required_approvals=body.required_approvals,
        risk_level=body.risk_level,
        title=body.title,
        gate_payload=body.gate_payload,
        expires_at=body.expires_at,
    )
    await emit_event(broadcaster, approval_events.requested(request))
    return request


@router.get("", response_model=list[ApprovalSummary])
async def list_approvals(
    service: ServiceDep,
    principal: ReaderDep,
    actor: DeciderDep,
    status_filter: Annotated[GateStatus | None, Query(alias="status")] = None,
    gate_type: Annotated[GateType | None, Query()] = None,
    project_id: Annotated[uuid.UUID | None, Query()] = None,
    agent_run_id: Annotated[uuid.UUID | None, Query()] = None,
    mine: Annotated[bool, Query()] = False,
) -> list[ApprovalSummary]:
    """The approval inbox: workspace-scoped, critical risk first. ``mine`` uses the
    same live approver as a decision, so a deciding token sees what it can resolve."""
    return await service.list(
        workspace_id=principal.workspace_id,
        actor=actor,
        status=status_filter,
        gate_type=gate_type,
        project_id=project_id,
        agent_run_id=agent_run_id,
        mine=mine,
    )


@router.get("/count", response_model=ApprovalCount)
async def count_approvals(
    service: ServiceDep,
    principal: ReaderDep,
    actor: DeciderDep,
    status_filter: Annotated[GateStatus, Query(alias="status")] = GateStatus.PENDING,
    mine: Annotated[bool, Query()] = False,
) -> ApprovalCount:
    """Pending-count badge; matches the inbox length by construction."""
    count = await service.count(
        workspace_id=principal.workspace_id,
        actor=actor,
        status=status_filter,
        mine=mine,
    )
    return ApprovalCount(count=count)


@router.get("/settings", response_model=ApprovalSettings)
def get_approval_settings(principal: ReaderDep, session: DbSession) -> ApprovalSettings:
    """The workspace's approval settings."""
    return approval_settings(session, principal.workspace_id)


@router.put("/settings", response_model=ApprovalSettings)
def put_approval_settings(
    principal: AdminDep, session: DbSession, body: ApprovalSettings
) -> ApprovalSettings:
    """Change the workspace's approval settings (admin, audited)."""
    workspace = session.get(Workspace, principal.workspace_id)
    if workspace is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="workspace not found")
    workspace.settings = {**(workspace.settings or {}), APPROVAL_SETTINGS: body.model_dump()}
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action="approvals.settings_updated",
            actor_id=principal.user_id,
            target_type="workspace",
            target_id=workspace.id,
            result="success",
            details=body.model_dump(),
        )
    )
    session.commit()
    return body


@router.get("/{approval_id}", response_model=ApprovalView)
async def get_approval(
    service: ServiceDep, principal: ReaderDep, actor: DeciderDep, approval_id: uuid.UUID
) -> ApprovalView:
    """One gate (workspace-scoped; cross-workspace ids look nonexistent)."""
    try:
        return await service.view(approval_id, workspace_id=principal.workspace_id, actor=actor)
    except ApprovalNotFoundError:
        raise _not_found(approval_id) from None


@router.get("/{approval_id}/context", response_model=ApprovalContext)
async def get_approval_context(
    service: ServiceDep, principal: ReaderDep, approval_id: uuid.UUID, session: DbSession
) -> ApprovalContext:
    """The spec's nine "must-show" items, built by the gate's provider."""
    try:
        return await service.get_context(
            approval_id, workspace_id=principal.workspace_id, session=session
        )
    except ApprovalNotFoundError:
        raise _not_found(approval_id) from None


@router.get("/{approval_id}/decisions", response_model=list[ApprovalDecisionRecord])
async def list_approval_decisions(
    service: ServiceDep, principal: ReaderDep, approval_id: uuid.UUID
) -> list[ApprovalDecisionRecord]:
    """The immutable per-approver decision trail."""
    try:
        return await service.decisions(approval_id, workspace_id=principal.workspace_id)
    except ApprovalNotFoundError:
        raise _not_found(approval_id) from None


@router.post("/{approval_id}/decision", response_model=ApprovalResolution)
async def decide_approval(
    service: ServiceDep,
    principal: ReaderDep,
    session: DbSession,
    actor: DeciderDep,
    broadcaster: BroadcasterDep,
    approval_id: uuid.UUID,
    body: ApprovalDecisionRequest,
) -> ApprovalResolution:
    """Approve / reject / request changes / escalate a gate.

    The decider identity is the authenticated principal — never the request
    body — and authorization is the domain ``ApprovalAuthorizer`` (the same
    one every other surface calls), so accountability cannot be forged. The
    surface recorded with the decision comes from the credential, never a header.
    A decision that names the ``revision`` of the context it was made on is refused with
    ``409`` ``approval_changed`` once the gate shows something else.
    A run's ``spec`` gate is not approved while a held-out scenario drafted for its
    spec is undecided (#288): ``409`` ``held_out_scenarios_undecided``, checked after
    the gate's status and the authorizer, before the vote is recorded.
    Approving one records the world-model facts the spec rests on (#775); ``422`` for a
    ``fact_ids`` entry that is no fact of this workspace.
    """
    spec_approval = SpecApproval(session, principal.workspace_id)

    async def before_decision(gate: ApprovalRequest) -> None:
        if body.revision is not None:
            shown = await service.get_context(
                approval_id, workspace_id=principal.workspace_id, session=session
            )
            if shown.revision != body.revision:
                raise ContextChanged
        if (
            body.decision is not ApprovalAction.APPROVE
            or gate.gate_type is not GateType.SPEC
            or gate.workflow_run_id is None
        ):
            return
        ensure_scenarios_decided(
            session, workspace_id=gate.workspace_id, workflow_run_id=gate.workflow_run_id
        )
        spec_id = spec_of_run(session, gate.workspace_id, gate.workflow_run_id)
        if spec_id is not None:
            # Choosing the facts takes up to five seconds, which no other request waits for.
            await run_in_threadpool(
                spec_approval.begin,
                spec_id,
                actor=str(principal.user_id),
                fact_ids=body.fact_ids,
                workflow_run_id=gate.workflow_run_id,
            )

    try:
        with spec_approval:
            resolution = await service.resolve(
                approval_id,
                body,
                actor,
                workspace_id=principal.workspace_id,
                before_decision=before_decision,
            )
            spec_approval.approved = resolution.status is GateStatus.APPROVED
            # Kept until the gate has the approvals it asks for.
            spec_approval.voted = resolution.status is GateStatus.PENDING
    except ApprovalNotFoundError:
        raise _not_found(approval_id) from None
    except AuthorizationError as err:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=err.reason) from None
    except AlreadyResolvedError as err:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"approval {approval_id} is already {err.status.value}",
        ) from None
    except ContextChanged:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="approval_changed: what this approval shows is not what was decided on; "
            "read it again",
        ) from None
    except DuplicateDecisionError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="this approver has already voted on this gate",
        ) from None
    except UnknownFactsError as err:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(err)
        ) from None
    except ScenariosUndecided as err:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": "held_out_scenarios_undecided",
                "message": str(err),
                "scenario_ids": [str(i) for i in err.scenario_ids],
            },
        ) from None

    request = await service.get(approval_id, workspace_id=principal.workspace_id)
    if resolution.status is GateStatus.PENDING:  # a partial approval or an escalation
        escalated = body.decision is ApprovalAction.ESCALATE
        event = approval_events.updated(
            request, reason="escalated" if escalated else "partially_approved"
        )
    else:
        event = approval_events.decided(request, decided_by=actor.actor_ref, surface=actor.surface)
    await emit_event(broadcaster, event)
    return resolution


__all__ = ["router"]
