"""The runner protocol: an external runner leases a parked run and reports back (#208).

Mounted only with ``SCF_RUNNER_PROTOCOL_ENABLED``. A person registers a runner and leases
with their own credential; the lease's token is then the only credential of the run's
routes, and is accepted nowhere else. See ``docs/architecture/runner-protocol.md``.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import func, select

from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal, SettingsDep
from scf_api.observability.redaction import redact_text
from scf_api.routers._rbac import require_permission
from scf_api.services.agent_dispatch import STRIPPED_CONTEXT
from scf_api.services.external_runs import (
    RunnerCaller,
    claim_end,
    end_external_run,
    lease_run,
    may_run,
    observer_of,
    renew_lease,
    runner_sink,
    verify_runner_token,
)
from scf_contracts import ENFORCEMENT, AgentRunResult, RunEventDraft, RunEventType, RunStatus
from scf_contracts.enums import RunStopReason
from scf_db.models import AgentRunEvent, ExternalRunner, User

router = APIRouter(prefix="/runner", tags=["runner"])

#: What a runner may report. The run's start, its state, its artifacts and its end are
#: SCF's record: a runner that could write them could end every follower's stream.
RUNNER_EVENT_TYPES = frozenset(
    {
        RunEventType.AGENT_MESSAGE,
        RunEventType.TOOL_REQUESTED,
        RunEventType.TOOL_COMPLETED,
        RunEventType.PERMISSION_REQUESTED,
        RunEventType.PERMISSION_GRANTED,
        RunEventType.PERMISSION_DENIED,
        RunEventType.GIT_CHANGED,
        RunEventType.COST_UPDATED,
    }
)
#: A NUL as ``json.dumps`` writes it, and not the text ``\\u0000`` itself.
_NUL = re.compile(r"(?<!\\)(?:\\\\)*\\u0000")
MAX_BATCH = 100
MAX_PAYLOAD_BYTES = 65_536
#: Events one run may hold: a runner is not trusted to stop by itself.
MAX_RUN_EVENTS = 10_000

RunnerPrincipalDep = Annotated[Principal, Depends(require_permission(Permission.RUN_AGENT))]


class _Body(BaseModel):
    """An unknown field is refused, so a claim SCF ignores never looks accepted."""

    model_config = ConfigDict(extra="forbid")


def _storable(text: str) -> str:
    """Refuse what Postgres cannot store: a NUL, or half of a surrogate pair."""
    if "\x00" in text:
        raise ValueError("a NUL character is not allowed")
    text.encode("utf-8")
    return text


def _person(principal: Principal, session: DbSession) -> uuid.UUID:
    """The person behind the credential: a runner has an owner, so no unbound key has one."""
    bound = not principal.agent and principal.user_id != principal.credential_id
    if not bound or not may_run(session.get(User, principal.user_id), principal.workspace_id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, detail="a runner needs the credential of a person"
        )
    return principal.user_id


class RegisterRunner(_Body):
    name: str = Field(min_length=1, max_length=255)

    _name = field_validator("name")(_storable)


class RegisteredRunner(BaseModel):
    id: uuid.UUID
    name: str
    #: How this runner's events name it (ADR-0022).
    observed_by: str


@router.post(
    "/registrations",
    response_model=RegisteredRunner,
    status_code=status.HTTP_201_CREATED,
    summary="Register an external runner of the caller.",
)
def register(
    body: RegisterRunner, principal: RunnerPrincipalDep, session: DbSession
) -> RegisteredRunner:
    runner = ExternalRunner(
        workspace_id=principal.workspace_id,
        owner_user_id=_person(principal, session),
        name=redact_text(body.name),
    )
    session.add(runner)
    session.commit()
    return RegisteredRunner(id=runner.id, name=runner.name, observed_by=observer_of(runner.id))


class LeaseRequest(_Body):
    runner_id: uuid.UUID
    #: The parked run to lease; the one parked longest when absent.
    run_id: uuid.UUID | None = None


class LeasedRun(BaseModel):
    run_id: uuid.UUID
    token: str
    expires_at: datetime
    key: str | None = None
    objective: str
    description: str | None = None
    acceptance_criteria: list[dict[str, Any]] = Field(default_factory=list)
    #: The context the caller of ``POST /agent/runs`` gave, without SCF's own keys.
    context: dict[str, Any] = Field(default_factory=dict)


@router.post(
    "/leases",
    response_model=LeasedRun,
    responses={204: {"description": "No run is parked."}},
    summary="Lease one parked run of the workspace.",
)
def lease(
    body: LeaseRequest,
    principal: RunnerPrincipalDep,
    session: DbSession,
    settings: SettingsDep,
    response: Response,
) -> Any:
    owner = _person(principal, session)
    runner = session.scalar(
        select(ExternalRunner).where(
            ExternalRunner.id == body.runner_id,
            ExternalRunner.workspace_id == principal.workspace_id,
            ExternalRunner.owner_user_id == owner,
        )
    )
    if runner is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="runner not found")
    leased = lease_run(session, runner, run_id=body.run_id, seconds=settings.runner_lease_seconds)
    if leased is None:
        if body.run_id is None:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        # One answer for a run leased, ended, paused, unknown or of another workspace.
        raise HTTPException(status.HTTP_409_CONFLICT, detail="this run cannot be leased")
    response.headers["Cache-Control"] = "no-store"  # the token: no replay store keeps it
    inputs = leased.run.inputs or {}
    context = inputs.get("context") or {}
    return LeasedRun(
        run_id=leased.run.id,
        token=leased.token,
        expires_at=leased.expires_at,
        key=inputs.get("key"),
        objective=inputs.get("objective") or "",
        description=inputs.get("description"),
        acceptance_criteria=inputs.get("acceptance_criteria") or [],
        context={k: v for k, v in context.items() if k not in STRIPPED_CONTEXT},
    )


def require_lease(
    run_id: uuid.UUID,
    session: DbSession,
    authorization: Annotated[str | None, Header()] = None,
) -> RunnerCaller:
    """Accept only the live lease token of the run in the path; every refusal is one 401."""
    scheme, _, token = (authorization or "").partition(" ")
    caller = (
        verify_runner_token(session, token.strip(), run_id) if scheme.lower() == "bearer" else None
    )
    if caller is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="this route accepts only its own run's live lease token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return caller


LeaseDep = Annotated[RunnerCaller, Depends(require_lease)]


class LeaseExpiry(BaseModel):
    expires_at: datetime


def _over() -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, detail="this lease is over")


@router.post(
    "/runs/{run_id}/renew", response_model=LeaseExpiry, summary="Renew the lease (its token only)."
)
def renew(caller: LeaseDep, session: DbSession, settings: SettingsDep) -> LeaseExpiry:
    expires_at = renew_lease(session, caller, settings.runner_lease_seconds)
    if expires_at is None:
        raise _over()
    return LeaseExpiry(expires_at=expires_at)


class RunnerEvent(_Body):
    """One event as a runner reports it: SCF adds its number, time and observer."""

    type: RunEventType
    summary: str = Field(max_length=2_000)
    payload: dict[str, Any] = Field(default_factory=dict)
    #: The runner's own rules decided or did this; stored as ``gated_by``, never as SCF's.
    gated: bool = False
    #: A repeat with the same id is stored once.
    event_id: str | None = Field(default=None, min_length=1, max_length=200)

    _summary = field_validator("summary")(_storable)

    @field_validator("payload")
    @classmethod
    def _bounded(cls, payload: dict[str, Any]) -> dict[str, Any]:
        text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        if _NUL.search(text):
            raise ValueError("a NUL character is not allowed")
        if len(text.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise ValueError(f"a payload holds at most {MAX_PAYLOAD_BYTES} bytes")
        return payload

    @model_validator(mode="after")
    def _reportable(self) -> RunnerEvent:
        if self.type not in RUNNER_EVENT_TYPES:
            raise ValueError(f"{self.type.value} events are SCF's own record")
        if self.gated and ENFORCEMENT[self.type] != "gated":
            raise ValueError(f"nothing gates a {self.type.value} event")
        return self


class RunnerEvents(_Body):
    events: list[RunnerEvent] = Field(min_length=1, max_length=MAX_BATCH)


@router.post(
    "/runs/{run_id}/events",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Append events to the leased run (its token only).",
)
def append_events(body: RunnerEvents, caller: LeaseDep, session: DbSession) -> None:
    held = session.scalar(
        select(func.count()).select_from(AgentRunEvent).where(AgentRunEvent.run_id == caller.run_id)
    )
    if (held or 0) + len(body.events) > MAX_RUN_EVENTS:
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail=f"a run holds at most {MAX_RUN_EVENTS} events"
        )
    session.commit()  # the sink writes through its own session
    sink = runner_sink(session, caller)
    for event in body.events:
        draft = RunEventDraft(type=event.type, summary=event.summary, payload=event.payload)
        if not sink.emit(draft, idempotency_key=event.event_id, gated=event.gated):
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="not every event was stored; retry them with the same event_id",
            )


class RunnerResult(_Body):
    status: Literal["succeeded", "failed", "escalated", "cancelled"]
    summary: str | None = Field(default=None, max_length=20_000)

    @field_validator("summary")
    @classmethod
    def _text(cls, summary: str | None) -> str | None:
        return None if summary is None else _storable(summary)


@router.post(
    "/runs/{run_id}/result",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="End the leased run, once (its token only).",
)
def submit_result(body: RunnerResult, caller: LeaseDep, session: DbSession) -> None:
    if not claim_end(session, caller):
        raise _over()
    observer = observer_of(caller.runner_id)
    summary = redact_text(body.summary) if body.summary else None
    failed = body.status != "succeeded"
    detail = (summary or f"the external runner reported {body.status}") if failed else None
    result = AgentRunResult(
        run_id=caller.run_id,
        status=RunStatus(body.status),
        summary=summary,
        error=detail,
        stop_reason=RunStopReason.ERROR if failed else None,
        stop_detail=detail,
        artifacts={"executed_by": observer},
    )
    end_external_run(session, caller.run_id, result, observed_by=observer)
