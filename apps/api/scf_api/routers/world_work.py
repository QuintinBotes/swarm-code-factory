"""What waits for a person and runs in the background of the world model (#771).

Under ``/world`` like :mod:`scf_api.routers.world`, whose rules hold here too: only a person
signed in on the web decides, and each decision has its own audit entry. Retrying or
cancelling background work needs ADMIN.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from scf_api.deps import DbSession, get_current_principal
from scf_api.routers import knowledge
from scf_api.routers.world import (
    _MAX_OFFSET,
    AdminDep,
    PersonDep,
    ReaderDep,
    ServiceDep,
    _audit,
    _decide,
    _people,
    _proposals_out,
)
from scf_api.schemas.world import (
    ActivityListOut,
    ActivityOut,
    DecideManyIn,
    DecideManyOut,
    OneOfManyOut,
    ProposalDecisionIn,
    QueueOut,
    WorldJobsOut,
)
from scf_api.services.world_work import list_jobs, queue_counts
from scf_db.models import AuditLog, KnowledgeSyncRun
from scf_db.models.enums import RunStatus
from scf_db.models.world import WorldDocument, WorldJob
from scf_world.documents import cancel_document, retry_document
from scf_world.jobs import cancel_job, retry_job

router = APIRouter(prefix="/world", tags=["world"], dependencies=[Depends(get_current_principal)])

JobKind = Literal["document", "upkeep", "sync"]
_TABLES = {"document": WorldDocument, "upkeep": WorldJob, "sync": KnowledgeSyncRun}
_CANCELLED_SYNC = "an admin cancelled it"


@router.get("/queue", response_model=QueueOut)
def get_queue(principal: ReaderDep, service: ServiceDep) -> QueueOut:
    """How much waits for a person. The lists are ``/world/proposals``, ``/conflicts``,
    ``/facts?doubtful=true`` and ``/documents?failed=true``."""
    return queue_counts(service, principal.workspace_id, now=datetime.now(UTC))


@router.post("/proposals/decisions", response_model=DecideManyOut)
def decide_many(principal: PersonDep, service: ServiceDep, body: DecideManyIn) -> DecideManyOut:
    """Decide up to 100 proposals, each on its own: one that fails leaves the rest be."""
    session, workspace_id = service.session, principal.workspace_id
    decided, errors = {}, {}
    # A rejection locks its fact's row and an acceptance takes this one: always this one first.
    service.repository.lock_names(workspace_id)
    for one in body.decisions:
        try:
            with session.begin_nested():
                outcome = _decide(
                    principal,
                    service,
                    one.proposal_id,
                    ProposalDecisionIn(accept=one.accept, reason=one.reason),
                )
            decided[one.proposal_id] = outcome.proposal
        except HTTPException as exc:
            errors[one.proposal_id] = str(exc.detail)
        except SQLAlchemyError:
            errors[one.proposal_id] = "it could not be saved; try again"
    session.commit()
    shown = {row.id: row for row in _proposals_out(service, workspace_id, list(decided.values()))}
    return DecideManyOut(
        items=[
            OneOfManyOut(
                proposal_id=proposal_id,
                decided=proposal_id in shown,
                error=None if proposal_id in shown else errors.get(proposal_id),
                proposal=shown.get(proposal_id),
            )
            for proposal_id in dict.fromkeys(one.proposal_id for one in body.decisions)
        ]
    )


@router.get("/jobs", response_model=WorldJobsOut)
def get_jobs(
    principal: ReaderDep,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> WorldJobsOut:
    """The readings, upkeep and syncs that run, failed or wait, with the reason and cost."""
    rows = list_jobs(
        session,
        principal.workspace_id,
        syncable=knowledge.syncable,
        limit=limit + 1,
        offset=offset,
    )
    return WorldJobsOut(
        items=rows[:limit], next_cursor=offset + limit if len(rows) > limit else None
    )


def _job(session: DbSession, workspace_id: uuid.UUID, kind: JobKind, job_id: uuid.UUID) -> None:
    table = _TABLES[kind]
    found = session.scalar(
        select(table.id).where(table.id == job_id, table.workspace_id == workspace_id)
    )
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"no {kind} job {job_id}")


@router.post("/jobs/{kind}/{job_id}/retry", status_code=status.HTTP_204_NO_CONTENT)
def retry_a_job(
    principal: AdminDep,
    service: ServiceDep,
    factory: knowledge.KnowledgeSessionFactoryDep,
    knowledge_service: knowledge.KnowledgeServiceDep,
    settings: knowledge.SettingsDep,
    response: Response,
    kind: JobKind,
    job_id: uuid.UUID,
) -> None:
    """Start work again that failed or that an admin cancelled."""
    session = service.session
    _job(session, principal.workspace_id, kind, job_id)
    if kind == "sync":
        run = session.get_one(KnowledgeSyncRun, job_id)
        done = run.status is RunStatus.FAILED
        if done:
            knowledge.sync(
                knowledge_service,
                factory,
                principal,
                knowledge.SyncRequest(source_id=str(run.knowledge_source_id)),
                response,
                settings,
            )
            response.status_code = status.HTTP_204_NO_CONTENT
    elif kind == "upkeep":
        done = retry_job(session, job_id, now=datetime.now(UTC))
    else:
        done = retry_document(session, job_id)
    if not done:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="this can't be started again now")
    _audit(service, principal, "job_retried", target_type=f"world_{kind}", target_id=job_id)
    session.commit()


@router.post("/jobs/{kind}/{job_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
def cancel_a_job(
    principal: AdminDep, service: ServiceDep, kind: JobKind, job_id: uuid.UUID
) -> None:
    """Stop work that waits or runs. A reading that runs stops at its next page and leaves
    nothing behind."""
    session = service.session
    _job(session, principal.workspace_id, kind, job_id)
    if kind == "sync":
        changed = session.scalar(
            update(KnowledgeSyncRun)
            .where(KnowledgeSyncRun.id == job_id, KnowledgeSyncRun.status == RunStatus.PENDING)
            .values(
                status=RunStatus.CANCELLED, error=_CANCELLED_SYNC, finished_at=datetime.now(UTC)
            )
            .returning(KnowledgeSyncRun.id)
        )
        done = changed is not None
    else:
        done = (cancel_job if kind == "upkeep" else cancel_document)(session, job_id)
    if not done:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="this can't be cancelled now")
    _audit(service, principal, "job_cancelled", target_type=f"world_{kind}", target_id=job_id)
    session.commit()


@router.get("/activity", response_model=ActivityListOut)
def get_activity(
    principal: ReaderDep,
    service: ServiceDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> ActivityListOut:
    """What changed in the world model lately and who did it, newest first."""
    session, workspace_id = service.session, principal.workspace_id
    rows = session.scalars(
        select(AuditLog)
        .where(AuditLog.workspace_id == workspace_id, AuditLog.action.startswith("world."))
        .order_by(AuditLog.created_at.desc(), AuditLog.id)
        .limit(limit + 1)
        .offset(offset)
    ).all()
    people = _people(service, workspace_id, [str(row.actor_id) for row in rows if row.actor_id])
    about = {row.id: row.target_id for row in rows if row.target_type == "world_entity"}
    facts = {row.id: fact_id for row in rows if (fact_id := _fact_of(row)) is not None}
    found = service.repository.facts_by_ids(workspace_id, list(set(facts.values())))
    subjects = {fact.id: fact.subject_id for fact in found.values()}
    about |= {row_id: subjects.get(fact_id) for row_id, fact_id in facts.items()}
    things = service.repository.entities_by_ids(workspace_id, {i for i in about.values() if i})
    items = []
    for row in rows[:limit]:
        thing = things.get(about.get(row.id) or uuid.UUID(int=0))
        items.append(
            ActivityOut(
                id=row.id,
                action=row.action,
                actor=people.get(str(row.actor_id)),
                created_at=row.created_at,
                thing_id=thing.id if thing else None,
                thing=thing.label if thing else None,
            )
        )
    return ActivityListOut(items=items, next_cursor=offset + limit if len(rows) > limit else None)


def _fact_of(row: AuditLog) -> uuid.UUID | None:
    """The fact an audit entry is about."""
    if row.target_type == "world_fact":
        return row.target_id
    said = row.details.get("fact_id")
    return uuid.UUID(said) if isinstance(said, str) else None
