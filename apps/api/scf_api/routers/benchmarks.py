"""Authenticated benchmark management router (F35) — ``/api/v1/benchmarks``.

Reads require ``member`` (READ); external submission ingest requires WRITE
(so the read-only ``viewer``/``agent-runner`` roles cannot submit, AC18);
verify / publish / flag are ``admin``-only moderation actions. All access is
scoped by the authenticated principal's workspace — a cross-workspace id
surfaces as 404, never a leak.

Internal agent-driven runs now exist for the F41 Self-Eval Gate: the
``scf.self_eval.run`` worker task (``scf_worker.tasks.self_eval_run``) drives
the live ``ProductionEvalRunner`` over a workspace's PRIVATE per-repo suite and
records the baseline the gate blocks regressions against. They run in the worker,
not this request path — a private-suite run is minutes-long and agent-driven — so
there is no inline ``POST /runs`` here. This public F35 router remains the
external submit -> verify -> moderate -> rank path for shared community suites.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select

from scf_api.auth.rbac import Permission
from scf_api.db import get_session_factory
from scf_api.deps import DbSession, Principal, get_current_principal
from scf_api.routers._rbac import require_permission
from scf_api.schemas.benchmark import (
    BenchmarkCheckOut,
    BenchmarkScheduleOut,
    BenchmarkSuiteOut,
    FlagRequest,
    PublishRequest,
    SubmissionOut,
    SubmitBenchmarkRequest,
    VerifyResponse,
)
from scf_api.services.benchmark_service import (
    BenchmarkService,
    NotVerifiedError,
    SubmissionNotFoundError,
    SubmissionTooLargeError,
    SuiteContentDriftError,
    SuiteNotFoundError,
)
from scf_api.settings import get_settings
from scf_contracts.audit import AuditEvent
from scf_db.audit.writer import SqlAuditWriter
from scf_db.benchmark_checks import (
    MEASURED,
    SETTING,
    BenchmarkSchedule,
    checks,
    promotion_hold,
    schedule,
)
from scf_db.models import Workspace
from scf_db.models.benchmark import BenchmarkSubmission, BenchmarkSuite, SelfEvalBaseline
from scf_eval.benchmark import BenchmarkScore, SubmissionStatus, VerificationResult, Visibility

router = APIRouter(
    prefix="/benchmarks",
    tags=["benchmarks"],
    dependencies=[Depends(get_current_principal)],
)

ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]
WriterDep = Annotated[Principal, Depends(require_permission(Permission.WRITE))]
AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]


def get_benchmark_service() -> BenchmarkService:
    """Build the benchmark service (overridable in tests via DI)."""
    settings = get_settings()
    return BenchmarkService(
        session_factory=get_session_factory(),
        benchmark_root=settings.benchmark_dir,
        epsilon=settings.benchmark_verify_epsilon,
        max_submission_bytes=settings.benchmark_submission_max_bytes,
    )


ServiceDep = Annotated[BenchmarkService, Depends(get_benchmark_service)]


def _suite_dto(suite: BenchmarkSuite) -> BenchmarkSuiteOut:
    return BenchmarkSuiteOut(
        slug=suite.slug,
        version=suite.version,
        title=suite.title,
        description=suite.description,
        task_count=suite.task_count,
        primary_metric=suite.primary_metric,
        content_hash=suite.content_hash,
        frozen=suite.frozen,
        published=suite.published,
    )


def _submission_dto(row: BenchmarkSubmission, suite: BenchmarkSuite) -> SubmissionOut:
    return SubmissionOut(
        id=row.id,
        benchmark_slug=suite.slug,
        benchmark_version=suite.version,
        model_label=row.model_label,
        agent_mode=row.agent_mode,
        forge_version=row.forge_version,
        composite_score=float(row.composite_score) if row.composite_score is not None else None,
        scores=BenchmarkScore.model_validate(row.scores) if row.scores else None,
        status=SubmissionStatus(row.status),
        visibility=Visibility(row.visibility),
        verified=row.verified,
        verification=VerificationResult.model_validate(row.verification)
        if row.verification
        else None,
        submitter_name=row.submitter_name,
        submitter_org=row.submitter_org,
        submitted_at=row.submitted_at,
    )


def _check_dto(row: BenchmarkSubmission, suite: BenchmarkSuite) -> BenchmarkCheckOut:
    config = row.config or {}
    return BenchmarkCheckOut(
        id=row.id,
        benchmark_slug=suite.slug,
        benchmark_version=suite.version,
        status=row.status,
        resolve_rate=row.composite_score,
        baseline_rate=config.get("baseline_rate"),
        margin=config.get("margin"),
        trigger=config.get("trigger"),
        changed=config.get("changed") or [],
        models=config.get("models") or {},
        policy_digest=config.get("policy_digest"),
        prompts_digest=config.get("prompts_digest"),
        reason=config.get("reason"),
        cases_run=len((row.scores or {}).get("cases") or []),
        submitted_at=row.submitted_at,
    )


def _schedule_out(session: DbSession, principal: Principal) -> BenchmarkScheduleOut:
    rows = session.execute(checks(principal.workspace_id).limit(50)).all()
    return BenchmarkScheduleOut(
        schedule=schedule(session, principal.workspace_id),
        promotion_hold=promotion_hold(session, principal.workspace_id),
        checks=[_check_dto(row, suite) for row, suite in rows],
    )


def _person(principal: Principal) -> None:
    if not principal.decides:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only a person changes the benchmarks")


# Declared before /{slug}/{version}, as the /submissions routes are.
@router.get("/schedule", response_model=BenchmarkScheduleOut)
def get_schedule(principal: ReaderDep, session: DbSession) -> BenchmarkScheduleOut:
    """The scheduled checks (#627): the setting, whether promotion is held, the newest 50."""
    return _schedule_out(session, principal)


@router.put("/schedule", response_model=BenchmarkScheduleOut)
def put_schedule(
    principal: AdminDep, session: DbSession, body: BenchmarkSchedule
) -> BenchmarkScheduleOut:
    """Turn the scheduled checks on or off and set their interval and margin (audited)."""
    _person(principal)
    workspace = session.get(Workspace, principal.workspace_id)
    assert workspace is not None  # the caller's own workspace
    before = (workspace.settings or {}).get(SETTING)
    workspace.settings = {**(workspace.settings or {}), SETTING: body.model_dump()}
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action="benchmark.schedule_updated",
            actor_id=principal.user_id,
            target_type="workspace",
            target_id=workspace.id,
            before=before,
            after=body.model_dump(),
        )
    )
    session.commit()
    return _schedule_out(session, principal)


@router.post("/{slug}/{version}/baseline", response_model=BenchmarkScheduleOut)
def accept_baseline(
    principal: AdminDep, session: DbSession, slug: str, version: str
) -> BenchmarkScheduleOut:
    """Freeze the suite's newest measured check as the baseline, clearing a hold (audited)."""
    found = session.execute(
        checks(principal.workspace_id).where(
            BenchmarkSuite.slug == slug,
            BenchmarkSuite.version == version,
            BenchmarkSubmission.status.in_(MEASURED),
        )
    ).first()
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no measured check of this suite")
    _person(principal)
    check, suite = found
    rate = float(check.composite_score or 0.0)
    total = len((check.scores or {}).get("cases") or [])
    baseline = session.scalars(
        select(SelfEvalBaseline).where(
            SelfEvalBaseline.workspace_id == principal.workspace_id,
            SelfEvalBaseline.benchmark_suite_id == suite.id,
        )
    ).one_or_none()
    if baseline is None:
        baseline = SelfEvalBaseline(
            workspace_id=principal.workspace_id, benchmark_suite_id=suite.id, resolved=0, total=0
        )
        session.add(baseline)
    before = baseline.baseline_rate
    baseline.baseline_rate, baseline.resolved, baseline.total = rate, round(rate * total), total
    baseline.config = {
        k: check.config.get(k) for k in ("models", "policy_digest", "prompts_digest")
    }
    baseline.recorded_by = principal.user_id
    check.status = "scored"
    check.config = {**check.config, "baseline_rate": rate, "accepted": True}
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action="benchmark.baseline_accepted",
            actor_id=principal.user_id,
            target_type="benchmark_submission",
            target_id=check.id,
            before={"baseline_rate": before},
            after={"baseline_rate": rate},
            details={"suite": f"{slug}@{version}"},
        )
    )
    session.commit()
    return _schedule_out(session, principal)


@router.get("", response_model=list[BenchmarkSuiteOut])
def list_suites(service: ServiceDep, principal: ReaderDep) -> list[BenchmarkSuiteOut]:
    return [_suite_dto(s) for s in service.list_suites(workspace_id=principal.workspace_id)]


# NOTE: the /submissions/{id} routes are declared BEFORE /{slug}/{version} —
# Starlette matches in declaration order and "submissions" would otherwise be
# captured as a {slug}.
@router.get("/submissions/{submission_id}", response_model=SubmissionOut)
def get_submission(
    service: ServiceDep, principal: ReaderDep, submission_id: uuid.UUID
) -> SubmissionOut:
    try:
        row, suite = service.get_submission(submission_id, workspace_id=principal.workspace_id)
    except SubmissionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return _submission_dto(row, suite)


@router.get("/{slug}/{version}", response_model=BenchmarkSuiteOut)
def get_suite(
    service: ServiceDep, principal: ReaderDep, slug: str, version: str
) -> BenchmarkSuiteOut:
    try:
        return _suite_dto(service.get_suite(slug, version, workspace_id=principal.workspace_id))
    except SuiteNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post(
    "/{slug}/{version}/submissions",
    response_model=SubmissionOut,
    status_code=status.HTTP_201_CREATED,
)
def submit(
    service: ServiceDep,
    principal: WriterDep,
    slug: str,
    version: str,
    body: SubmitBenchmarkRequest,
) -> SubmissionOut:
    try:
        row = service.ingest_submission(
            slug,
            version,
            body,
            workspace_id=principal.workspace_id,
            submitted_by=principal.user_id,
            actor=f"user:{principal.user_id}",
        )
    except SuiteNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SuiteContentDriftError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except SubmissionTooLargeError as exc:
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)) from exc
    suite = service.get_suite(slug, version, workspace_id=principal.workspace_id)
    return _submission_dto(row, suite)


@router.get("/{slug}/{version}/submissions", response_model=list[SubmissionOut])
def list_submissions(
    service: ServiceDep, principal: ReaderDep, slug: str, version: str
) -> list[SubmissionOut]:
    try:
        rows = service.list_submissions(slug, version, workspace_id=principal.workspace_id)
    except SuiteNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return [_submission_dto(row, suite) for row, suite in rows]


@router.post("/submissions/{submission_id}/verify", response_model=VerifyResponse)
def verify(service: ServiceDep, principal: AdminDep, submission_id: uuid.UUID) -> VerifyResponse:
    try:
        row, result = service.verify(
            submission_id,
            workspace_id=principal.workspace_id,
            actor=f"user:{principal.user_id}",
        )
    except SubmissionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SuiteContentDriftError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return VerifyResponse(
        submission_id=row.id,
        verification=result,
        status=SubmissionStatus(row.status),
    )


@router.post("/submissions/{submission_id}/publish", response_model=SubmissionOut)
def publish(
    service: ServiceDep,
    principal: AdminDep,
    submission_id: uuid.UUID,
    body: PublishRequest | None = None,
) -> SubmissionOut:
    try:
        row = service.publish(
            submission_id,
            workspace_id=principal.workspace_id,
            moderator_id=principal.user_id,
            force=bool(body and body.force),
            actor=f"user:{principal.user_id}",
        )
    except SubmissionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except NotVerifiedError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    _, suite = service.get_submission(submission_id, workspace_id=principal.workspace_id)
    return _submission_dto(row, suite)


@router.post("/submissions/{submission_id}/flag", response_model=SubmissionOut)
def flag(
    service: ServiceDep,
    principal: AdminDep,
    submission_id: uuid.UUID,
    body: FlagRequest,
) -> SubmissionOut:
    try:
        row = service.flag(
            submission_id,
            workspace_id=principal.workspace_id,
            moderator_id=principal.user_id,
            reason=body.reason,
            actor=f"user:{principal.user_id}",
        )
    except SubmissionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    _, suite = service.get_submission(submission_id, workspace_id=principal.workspace_id)
    return _submission_dto(row, suite)
