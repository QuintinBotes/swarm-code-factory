"""Delivered changes sampled for a person's audit, and each gate's measured error (#403).

Write access only, and every read and write is scoped to the caller's workspace: a
selected change in another workspace is a 404. A verdict is a person's, never an
API key's (403). Setting the sample rate needs admin. The report never names who
audited.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from scf_api.auth.rbac import Permission
from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.routers._rbac import require_permission
from scf_api.schemas.change_audit import (
    AuditSettings,
    AuditVerdictIn,
    ChangeAuditOut,
    GateReport,
)
from scf_api.services.change_audit import (
    AuditNotFound,
    VerdictRefused,
    list_audits,
    record_verdict,
    report,
    sample_rate,
    set_sample_rate,
)

router = APIRouter(
    prefix="/change-audits",
    tags=["change-audits"],
    dependencies=[Depends(get_current_principal)],
)

WriterDep = Annotated[Principal, Depends(require_permission(Permission.WRITE))]
AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]
SessionDep = Annotated[Session, Depends(get_db)]


@router.get("/settings", response_model=AuditSettings)
def get_settings(principal: WriterDep, session: SessionDep) -> AuditSettings:
    return AuditSettings(audit_sample_rate=sample_rate(session, principal.workspace_id))


@router.put("/settings", response_model=AuditSettings)
def put_settings(principal: AdminDep, session: SessionDep, body: AuditSettings) -> AuditSettings:
    set_sample_rate(session, principal.workspace_id, body.audit_sample_rate)
    session.commit()
    return body


@router.get("/report", response_model=GateReport)
def get_report(
    principal: WriterDep,
    session: SessionDep,
    since: Annotated[datetime, Query()],
    until: Annotated[datetime, Query()],
) -> GateReport:
    """Per gate, over the changes selected in ``[since, until)``."""
    gates = report(session, principal, since=since, until=until)
    return GateReport(since=since, until=until, gates=gates)


@router.get("", response_model=list[ChangeAuditOut])
def list_(principal: WriterDep, session: SessionDep, pending: bool = True) -> list[ChangeAuditOut]:
    """The selected changes, by default only those not yet audited."""
    rows = list_audits(session, principal, pending=pending)
    return [ChangeAuditOut.model_validate(row) for row in rows]


@router.put("/{audit_id}", response_model=ChangeAuditOut)
def put_verdict(
    principal: WriterDep, session: SessionDep, audit_id: uuid.UUID, body: AuditVerdictIn
) -> ChangeAuditOut:
    if not principal.decides:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only a person records an audit")
    try:
        row = record_verdict(session, principal, audit_id, body)
    except AuditNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such selected change") from None
    except VerdictRefused as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    session.commit()
    return ChangeAuditOut.model_validate(row)
