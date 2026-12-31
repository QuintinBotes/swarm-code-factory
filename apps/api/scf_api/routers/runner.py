"""The runner protocol: an external runner leases a parked run and reports back (#208).

Mounted only with ``SCF_RUNNER_PROTOCOL_ENABLED``. A person registers a runner and leases
with their own credential; the lease's token is then the only credential of the run's
routes, and is accepted nowhere else. See ``docs/architecture/runner-protocol.md``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy import func, select

from scf_api.auth.apikeys import RUNNERS_REGISTER
from scf_api.auth.rbac import Permission
from scf_api.deps import DbSession, Principal, SettingsDep
from scf_api.enqueue import WORKER_QUEUE, celery_app
from scf_api.observability.redaction import redact_text
from scf_api.routers._rbac import require_permission
from scf_api.services.agent_dispatch import STRIPPED_CONTEXT, repository_hosts
from scf_api.services.external_runs import (
    RUNNER_REPORT_KEY,
    RunnerCaller,
    claim_end,
    end_external_run,
    end_revoked_runs,
    ended_by,
    lease_run,
    may_run,
    observer_of,
    renew_lease,
    runner_sink,
    runners_allowed,
    verify_runner_token,
)
from scf_contracts import ENFORCEMENT, AgentRunResult, RunEventDraft, RunEventType, RunStatus
from scf_contracts.audit import AuditEvent
from scf_contracts.enums import RunStopReason
from scf_db.audit.writer import SqlAuditWriter
from scf_db.models import AgentRunEvent, ExternalRunner, ExternalRunnerOptIn, User

logger = logging.getLogger("scf_api.routers.runner")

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
RUNNERS_NOT_ALLOWED = "external_runner_not_allowed: this workspace has not opted in"
MAX_PAYLOAD_BYTES = 65_536
#: Events one run may hold: a runner is not trusted to stop by itself.
MAX_RUN_EVENTS = 10_000

AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]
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


def _owner(principal: Principal) -> uuid.UUID:
    """Whose runners the caller manages; a key bound to no person owns none."""
    if principal.agent:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, detail="a runner needs the credential of a person"
        )
    return principal.user_id


class RunnerOptIn(_Body):
    """Whether the workspace allows external runners (#263)."""

    enabled: bool = False
    #: Let any registered runner of the workspace lease any run, not only its starter's.
    any_runner: bool = False


@router.get("/opt-in", response_model=RunnerOptIn, summary="Whether external runners are allowed.")
def get_opt_in(principal: AdminDep, session: DbSession, settings: SettingsDep) -> RunnerOptIn:
    row = session.scalar(
        select(ExternalRunnerOptIn).where(
            ExternalRunnerOptIn.workspace_id == principal.workspace_id
        )
    )
    return RunnerOptIn(
        enabled=runners_allowed(session, principal.workspace_id, settings.environment),
        any_runner=row is not None and row.any_runner,
    )


@router.put("/opt-in", response_model=RunnerOptIn, summary="Allow or refuse external runners.")
def put_opt_in(body: RunnerOptIn, principal: AdminDep, session: DbSession) -> RunnerOptIn:
    """An administrator's own decision. Turning it off ends every parked and leased run."""
    person = _person(principal, session)
    row = session.scalar(
        select(ExternalRunnerOptIn).where(
            ExternalRunnerOptIn.workspace_id == principal.workspace_id
        )
    )
    if row is None:
        row = ExternalRunnerOptIn(workspace_id=principal.workspace_id)
        session.add(row)
    row.enabled, row.any_runner = body.enabled, body.any_runner
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action="external_runner.opt_in.updated",
            actor_id=person,
            target_type="external_runner_opt_in",
            severity="notice",
            details=body.model_dump(),
        )
    )
    session.commit()
    if not body.enabled:
        end_revoked_runs(session, principal.workspace_id)
    return body


def _allowed(principal: Principal, session: DbSession, settings: SettingsDep) -> None:
    if not runners_allowed(session, principal.workspace_id, settings.environment):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=RUNNERS_NOT_ALLOWED)


class RegisterRunner(_Body):
    name: str = Field(min_length=1, max_length=255)

    _name = field_validator("name")(_storable)


class RegisteredRunner(BaseModel):
    id: uuid.UUID
    name: str
    #: How this runner's events name it (ADR-0022).
    observed_by: str


def _registered(runner: ExternalRunner) -> RegisteredRunner:
    return RegisteredRunner(id=runner.id, name=runner.name, observed_by=observer_of(runner.id))


@router.get(
    "/registrations", response_model=list[RegisteredRunner], summary="The caller's own runners."
)
def list_registrations(principal: RunnerPrincipalDep, session: DbSession) -> list[RegisteredRunner]:
    rows = session.scalars(
        select(ExternalRunner)
        .where(
            ExternalRunner.workspace_id == principal.workspace_id,
            ExternalRunner.owner_user_id == _owner(principal),
            ExternalRunner.removed_at.is_(None),
        )
        .order_by(ExternalRunner.created_at, ExternalRunner.id)
    )
    return [_registered(row) for row in rows]


@router.delete(
    "/registrations/{runner_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a runner of the caller.",
)
def remove_registration(
    runner_id: uuid.UUID, principal: RunnerPrincipalDep, session: DbSession
) -> None:
    """It leases nothing more, and a lease it holds is void: that run ends when it expires."""
    owner = _owner(principal)
    runner = _own_runner(session, principal, owner, runner_id)
    if runner is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="runner not found")
    runner.removed_at = datetime.now(UTC)
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action="external_runner.removed",
            actor_id=owner,
            target_type="external_runner",
            target_id=runner.id,
            details={"runner_id": str(runner.id), "name": runner.name},
        )
    )
    session.commit()


def _own_runner(
    session: DbSession, principal: Principal, owner: uuid.UUID, runner_id: uuid.UUID
) -> ExternalRunner | None:
    return session.scalar(
        select(ExternalRunner).where(
            ExternalRunner.id == runner_id,
            ExternalRunner.workspace_id == principal.workspace_id,
            ExternalRunner.owner_user_id == owner,
            ExternalRunner.removed_at.is_(None),
        )
    )


@router.post(
    "/registrations",
    response_model=RegisteredRunner,
    status_code=status.HTTP_201_CREATED,
    summary="Register an external runner of the caller.",
)
def register(
    body: RegisterRunner,
    principal: RunnerPrincipalDep,
    session: DbSession,
    settings: SettingsDep,
) -> RegisteredRunner:
    """Only a personal token minted with ``register_runners`` may (#263)."""
    owner = _person(principal, session)
    if not principal.registers_runners:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail=f"registering a runner needs a personal token with {RUNNERS_REGISTER}",
        )
    _allowed(principal, session, settings)
    runner = ExternalRunner(
        id=uuid.uuid4(),
        workspace_id=principal.workspace_id,
        owner_user_id=owner,
        name=redact_text(body.name),
    )
    session.add(runner)
    SqlAuditWriter(session).emit(
        AuditEvent(
            workspace_id=principal.workspace_id,
            action="external_runner.registered",
            actor_id=owner,
            target_type="external_runner",
            target_id=runner.id,
            details={"runner_id": str(runner.id), "name": runner.name},
        )
    )
    session.commit()
    return _registered(runner)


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
    #: The repository target: where the change starts, and the one branch its bundle may
    #: carry. The runner fetches the code with its owner's own access.
    repo: str | None = None
    #: The server ``repo`` is on, such as ``github.com``.
    host: str | None = None
    base_branch: str | None = None
    base_commit: str | None = None
    branch: str | None = None
    #: The context the caller of ``POST /agent/runs`` gave, without SCF's own keys.
    context: dict[str, Any] = Field(default_factory=dict)
    #: What SCF tells its own agent about a governed run: the approved plan, and what the
    #: checks, a reviewer or a clarifier said of an earlier attempt (#264).
    guidance: dict[str, Any] = Field(default_factory=dict)


#: The keys of the run's context that ``guidance`` holds; every other SCF key stays inside.
_GUIDANCE = (
    "approved_plan",
    "failing_checks",
    "held_out_failed",
    "clarifications",
    "requested_changes",
)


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

    def refused(reason: str) -> None:
        """Audit a refused lease; what was asked for, never whether it exists."""
        SqlAuditWriter(session).emit(
            AuditEvent(
                workspace_id=principal.workspace_id,
                action="external_runner.lease_refused",
                actor_id=owner,
                target_type="agent_run",
                target_id=body.run_id,
                result="denied",
                reason=reason,
                details={"runner_id": str(body.runner_id)},
            )
        )
        session.commit()

    if not runners_allowed(session, principal.workspace_id, settings.environment):
        refused("not_opted_in")
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=RUNNERS_NOT_ALLOWED)
    runner = _own_runner(session, principal, owner, body.runner_id)
    if runner is None:
        refused("runner_not_found")
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="runner not found")
    leased = lease_run(session, runner, run_id=body.run_id, seconds=settings.runner_lease_seconds)
    if leased is None:
        if body.run_id is None:
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        # One answer for a run leased, ended, paused, unknown, of another workspace or
        # started by another person.
        refused("run_not_leasable")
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
        repo=leased.row.repo,
        host=repository_hosts(session, principal.workspace_id, [leased.row.repo]).get(
            leased.row.repo
        ),
        base_branch=leased.row.base_branch,
        base_commit=leased.row.base_commit,
        branch=leased.row.branch,
        context={
            k: v for k, v in context.items() if k not in STRIPPED_CONTEXT and k != "policy_commit"
        },
        guidance={k: context[k] for k in _GUIDANCE if k in context},
    )


def _lease_of(
    run_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    authorization: str | None,
    *,
    ended: bool = False,
) -> RunnerCaller:
    scheme, _, token = (authorization or "").partition(" ")
    caller = (
        verify_runner_token(session, token.strip(), run_id, ended=ended)
        if scheme.lower() == "bearer"
        else None
    )
    if caller is None or not runners_allowed(session, caller.workspace_id, settings.environment):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="this route accepts only its own run's live lease token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return caller


def require_lease(
    run_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    authorization: Annotated[str | None, Header()] = None,
) -> RunnerCaller:
    """Accept only the live lease token of the run in the path; every refusal is one 401."""
    return _lease_of(run_id, session, settings, authorization)


def require_lease_or_its_result(
    run_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    authorization: Annotated[str | None, Header()] = None,
) -> RunnerCaller:
    """As :func:`require_lease`, and the token of a lease that its own result ended."""
    return _lease_of(run_id, session, settings, authorization, ended=True)


LeaseDep = Annotated[RunnerCaller, Depends(require_lease)]
ResultLeaseDep = Annotated[RunnerCaller, Depends(require_lease_or_its_result)]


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


ReportedName = Annotated[str, Field(min_length=1, max_length=200)]


class RunnerReportBody(_Body):
    """What the runner says about its own run, stored and attested as its claim (#262)."""

    model: ReportedName | None = None
    #: The tools it invoked, in order: names only, never arguments.
    tool_calls: list[ReportedName] = Field(default_factory=list, max_length=1_000)
    isolation: ReportedName | None = None

    @field_validator("model", "isolation")
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        return None if value is None else redact_text(_storable(value))

    @field_validator("tool_calls")
    @classmethod
    def _names(cls, value: list[str]) -> list[str]:
        return [redact_text(_storable(name)) for name in value]


class ProofBody(_Body):
    """The tests that prove one criterion, as SCF's own agent names them (#384)."""

    kind: Literal["change", "keep", "check", "person"] = "change"
    #: At most what SCF runs for one criterion (``MAX_TESTS_PER_CRITERION``).
    tests: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(
        default_factory=list, max_length=10
    )
    check: ReportedName | None = None

    @field_validator("tests", "check")
    @classmethod
    def _text(cls, value: list[str] | str | None) -> list[str] | str | None:
        for text in [value] if isinstance(value, str) else value or []:
            _storable(text)
        return value


class RunnerResult(_Body):
    status: Literal["succeeded", "failed", "escalated", "cancelled"]
    summary: str | None = Field(default=None, max_length=20_000)
    #: ``git bundle create <file> <base_commit>..<branch>``, in base64 (#261).
    bundle: str | None = None
    attestation: RunnerReportBody | None = None
    #: Each acceptance criterion's id with its tests. A claim: SCF runs them itself (#264).
    criterion_proof: dict[ReportedName, ProofBody] = Field(default_factory=dict, max_length=100)

    @field_validator("summary")
    @classmethod
    def _text(cls, summary: str | None) -> str | None:
        return None if summary is None else _storable(summary)

    @field_validator("criterion_proof")
    @classmethod
    def _ids(cls, proof: dict[str, ProofBody]) -> dict[str, ProofBody]:
        for criterion in proof:
            _storable(criterion)
        return proof


def _result_schema() -> dict[str, Any]:
    """The body's schema with its nested models inline: ``$defs`` means nothing in OpenAPI."""
    schema = RunnerResult.model_json_schema()
    nested = schema.pop("$defs")
    properties = schema["properties"]
    report = nested["RunnerReportBody"]
    properties["attestation"] = {"anyOf": [report, {"type": "null"}], "default": None}
    properties["criterion_proof"]["additionalProperties"] = nested["ProofBody"]
    return schema


async def _result_body(request: Request, _caller: ResultLeaseDep) -> RunnerResult:
    """The result, read only once the lease token is checked: it may be large."""
    try:
        return RunnerResult.model_validate_json(await request.body())
    except ValidationError as exc:
        raise RequestValidationError(exc.errors(include_url=False)) from exc


def _enqueue_close_out(run_id: uuid.UUID) -> None:
    celery_app().send_task("agent.close_out_external_run", args=[str(run_id)], queue=WORKER_QUEUE)


def get_close_out_enqueue() -> Callable[[uuid.UUID], None]:
    return _enqueue_close_out


def _bundle(text: str, caller: RunnerCaller, limit: int) -> bytes:
    def refused(detail: str) -> HTTPException:
        return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)

    if caller.repo is None:
        raise refused("this run has no repository target")
    try:
        bundle = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise refused("the bundle is not base64") from exc
    if not bundle:
        raise refused("the bundle is empty")
    if len(bundle) > limit:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE, detail=f"a bundle holds at most {limit} bytes"
        )
    return bundle


@router.post(
    "/runs/{run_id}/result",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="End the leased run, once (its token only).",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _result_schema()}},
        }
    },
)
def submit_result(
    body: Annotated[RunnerResult, Depends(_result_body)],
    caller: ResultLeaseDep,
    session: DbSession,
    settings: SettingsDep,
    close_out: Annotated[Callable[[uuid.UUID], None], Depends(get_close_out_enqueue)],
) -> None:
    """With a bundle, SCF imports and delivers the change, and only then ends the run.

    The same result again answers as the first did, so a runner that lost the answer may
    repeat it. Any other result for a lease that is over is refused.
    """
    bundle = None
    if body.bundle is not None:
        bundle = _bundle(body.bundle, caller, settings.runner_bundle_max_bytes)
    observer = observer_of(caller.runner_id)
    summary = redact_text(body.summary) if body.summary else None
    failed = body.status != "succeeded"
    detail = (summary or f"the external runner reported {body.status}") if failed else None
    report = body.attestation.model_dump(exclude_defaults=True) if body.attestation else {}
    proof = {k: v.model_dump(exclude_none=True) for k, v in body.criterion_proof.items()}
    result = AgentRunResult(
        run_id=caller.run_id,
        status=RunStatus(body.status),
        summary=summary,
        error=detail,
        stop_reason=RunStopReason.ERROR if failed else None,
        stop_detail=detail,
        artifacts={
            "executed_by": observer,
            **({RUNNER_REPORT_KEY: report} if report else {}),
            **({"criterion_proof": proof} if proof else {}),
        },
    )
    digest = hashlib.sha256(body.model_dump_json().encode("utf-8")).hexdigest()
    claimed = claim_end(session, caller, result, bundle, digest=digest)
    if not claimed and not ended_by(session, caller, digest):
        raise _over()
    if bundle is None:
        # On a repeat this does nothing, unless the first try stopped before it.
        end_external_run(session, caller.run_id, result, observed_by=observer)
        return
    if not claimed:
        return
    try:
        close_out(caller.run_id)
    except Exception:  # stored: the worker's sweep closes the run out
        logger.exception("could not enqueue the close-out of external run %s", caller.run_id)
