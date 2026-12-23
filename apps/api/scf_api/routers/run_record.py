"""The run record a run process reaches through SCF's API (#256, spec 011 FR-011, FR-013).

One route per method of the run-record port (``scf_worker.run_record.RunRecord``, #238):
read the run's stored inputs, append an event (``emit``) or a step and its events
(``on_step``, #636), record the handoff, record each model call in
the cost ledger and read whether a hard spend cap stops the run (#472), so a run in its
own unit is metered and capped without a database credential. Each accepts only the
live run token of the run in its path (:func:`~scf_api.auth.run_token.require_run_token`)
and refuses every other credential.
Events, the handoff and model calls are stored by the same code the worker's in-process
record uses (``scf_api.services.run_record``).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from scf_api.auth.run_token import RunCaller, audit_run, require_run_token
from scf_api.deps import DbSession
from scf_api.observability.redaction import redact_text
from scf_api.services.run_record import (
    RunEventSink,
    record_handoff,
    record_step,
    record_usage,
    spend_cap_reason,
)
from scf_contracts import AgentRunResult, RunEventDraft, RunEventType, Step, events_for_step
from scf_db.models import AgentRun
from scf_obs.cost.models import ModelUsage

router = APIRouter(prefix="/agent/runs/{run_id}/record", tags=["run-record"])

#: The handoff route's path, for its own body bound (``SCF_RUN_HANDOFF_MAX_BODY_BYTES``):
#: a handoff carries every step of the run, tool output included.
HANDOFF_PATH = r"/agent/runs/[^/]+/record/handoff"

RunCallerDep = Annotated[RunCaller, Depends(require_run_token)]


def _factory(session: Session) -> Callable[[], Session]:
    """Fresh sessions on the request's database, as the worker's record opens its own."""
    bind = session.get_bind()
    return lambda: Session(bind)


@router.get("/inputs", summary="The run's stored objective (run token only).")
def read_inputs(caller: RunCallerDep, session: DbSession) -> dict[str, Any]:
    row = session.get(AgentRun, caller.run_id)
    return dict(row.inputs or {}) if row is not None else {}


#: What a run process emits itself (its start and its steps). The workflow's
#: ``thread.state`` notices and close-out's ``artifact.created``, ``cost.updated`` and
#: terminal events are SCF's own record: a run that could write them could hide an
#: escalation or end every follower's stream.
RUN_PROCESS_EVENT_TYPES = frozenset(
    {
        RunEventType.THREAD_STARTED,
        RunEventType.AGENT_MESSAGE,
        RunEventType.TOOL_REQUESTED,
        RunEventType.TOOL_COMPLETED,
        RunEventType.PERMISSION_REQUESTED,
        RunEventType.PERMISSION_GRANTED,
        RunEventType.PERMISSION_DENIED,
        RunEventType.GIT_CHANGED,
    }
)


@router.post(
    "/events",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Append one event to the run (run token only).",
)
def append_event(
    draft: RunEventDraft,
    caller: RunCallerDep,
    session: DbSession,
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", min_length=1, max_length=200)
    ] = None,
) -> None:
    """Numbered, redacted and truncated by SCF; a repeated ``Idempotency-Key`` stores once.

    Only the draft's type, summary and payload are read: the sequence number, time and
    provenance (``enforcement``, ``observed_by``, ``enforceable``) are SCF's.
    """
    if draft.type not in RUN_PROCESS_EVENT_TYPES:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{draft.type} events are SCF's own record, not the run's",
        )
    sink = RunEventSink(
        caller.run_id, caller.workspace_id, session_factory=_factory(session), redact=redact_text
    )
    if not sink.emit(draft, idempotency_key=idempotency_key):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="the event was not stored; retry it with the same Idempotency-Key",
        )


@router.post(
    "/steps",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Append one step to the run, with its events (run token only).",
)
def append_step(
    step: Step,
    caller: RunCallerDep,
    session: DbSession,
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", min_length=1, max_length=200)
    ] = None,
) -> None:
    """Saved at its index, redacted and truncated; a repeated ``Idempotency-Key`` stores once."""
    sink = RunEventSink(
        caller.run_id, caller.workspace_id, session_factory=_factory(session), redact=redact_text
    )
    for number, draft in enumerate(events_for_step(step)):
        key = f"{idempotency_key}:{number}" if idempotency_key else None
        if not sink.emit(draft, idempotency_key=key):
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="the step was not stored; retry it with the same Idempotency-Key",
            )
    with _factory(session)() as writer:
        record_step(writer, caller.run_id, caller.workspace_id, step, redact_text)
        writer.commit()


async def _handoff_body(request: Request, _caller: RunCallerDep) -> AgentRunResult:
    """The handoff, read only once the run token is checked.

    Its body may be far larger than any other route's (``HANDOFF_PATH``), so a caller
    without the run's token must be refused before it is read or parsed.
    """
    try:
        return AgentRunResult.model_validate_json(await request.body())
    except ValidationError as exc:
        raise RequestValidationError(exc.errors(include_url=False)) from exc


@router.post(
    "/handoff",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Record the run's handoff for close-out, once (run token only).",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/AgentRunResult"}}
            },
        }
    },
)
def record_run_handoff(
    result: Annotated[AgentRunResult, Depends(_handoff_body)],
    caller: RunCallerDep,
    session: DbSession,
) -> None:
    result = result.model_copy(update={"run_id": caller.run_id})
    with _factory(session)() as writer:
        if not record_handoff(writer, caller.run_id, caller.workspace_id, result):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail="this run's handoff is already recorded or closed out",
            )
        audit_run(writer, "agent_run.handoff_recorded", caller, actor_type="agent_runner")
        writer.commit()


#: Each count's bound, so their stored sum fits ``cost_event.total_tokens``.
MAX_TOKENS = 1_000_000_000


class RunUsage(BaseModel):
    """One model call, as the run reports it. Its ledger keys and time are SCF's."""

    request_id: str = Field(min_length=1, max_length=255)
    provider: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=255)
    kind: Literal["completion", "embedding", "rerank"] = "completion"
    prompt_tokens: int = Field(default=0, ge=0, le=MAX_TOKENS)
    completion_tokens: int = Field(default=0, ge=0, le=MAX_TOKENS)
    cache_read_tokens: int = Field(default=0, ge=0, le=MAX_TOKENS)
    cache_write_tokens: int = Field(default=0, ge=0, le=MAX_TOKENS)


@router.post(
    "/usage",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Record one model call of the run in the cost ledger (run token only).",
)
def record_run_usage(usage: RunUsage, caller: RunCallerDep, session: DbSession) -> None:
    """Priced and stored once per ``request_id``; a retry with the same id adds nothing.

    The time is SCF's, so a run cannot move its spend out of a budget's period.
    """
    call = ModelUsage(
        workspace_id=caller.workspace_id,
        occurred_at=datetime.now(UTC),
        **usage.model_dump(),
    )
    try:
        recorded = record_usage(_factory(session), caller.run_id, caller.workspace_id, call)
    except Exception as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="the call was not recorded; retry it with the same request_id",
        ) from exc
    if not recorded:  # the token's run is gone
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="run not found")


class SpendCap(BaseModel):
    """Why a hard spend cap over the run's workspace or project stops it, or ``None``."""

    reason: str | None = None


@router.get(
    "/spend-cap",
    summary="Whether a hard spend cap stops the run before its next model call (run token only).",
)
def read_spend_cap(caller: RunCallerDep, session: DbSession) -> SpendCap:
    """The in-flight check of #230 for a run in its own unit; the run asks before model calls."""
    try:
        reason = spend_cap_reason(_factory(session), caller.run_id, caller.workspace_id)
    except Exception as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, detail="the spend caps could not be read"
        ) from exc
    return SpendCap(reason=reason)


__all__ = ["HANDOFF_PATH", "router"]
