"""Temporal Activities — every workflow effect as one idempotent ``@activity.defn``.

Each activity takes a typed payload carrying ``workflow_run_id`` + ``workspace_id``
+ an ``idempotency_key`` and delegates to the **existing** slice services through
injected callables, so F25 wraps effect bodies rather than rewriting them.

Production paths fail closed (ADR-0007): an activity whose service is not
injected raises a non-retryable ``ActivityNotConfigured`` error. The stand-in
defaults (all-green agent result, passing checks, no-op notify/approval) run only
when the caller opts in with ``allow_fakes=True`` — tests, or a dev worker
started with ``SCF_ALLOW_FAKE_ACTIVITIES=1``. The stand-ins never invent a PR.

``persist_transition`` is the projection writer: it keeps the Postgres
``workflow_run`` row (+ an append-only transition list in ``context``) byte-faithful
so the board timeline / run-trace viewer / audit log are engine-agnostic. It is
idempotent on ``(workflow_run_id, idempotency_key)`` so Temporal's at-least-once
delivery never double-writes a transition. ``persist_station`` writes a line run's
``workflow_station_visit`` rows the same way, keyed by the visit id (spec K §4.3).
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, NoReturn

from temporalio import activity
from temporalio.exceptions import ApplicationError, ApplicationErrorCategory

from scf_contracts import RunStatus, WorkflowRun, WorkflowState
from scf_contracts.autonomy import PolicyApproval
from scf_contracts.legacy_names import BRANCH_PREFIX
from scf_contracts.lines import SERVICE_CATALOG, canonical_service
from scf_workflow.red_team_gate import evaluate_red_team
from scf_workflow.store import (
    STATION_KINDS,
    STATION_STATUS_RANK,
    InMemoryWorkflowStore,
    StationVisitStore,
    WorkflowStore,
)
from scf_workflow.temporal.converter import REDACTED, redact_secrets
from scf_workflow.temporal.ids import station_visit_id
from scf_workflow.temporal.names import legacy_name
from scf_workflow.temporal.payloads import (
    AgentRunResultDTO,
    ApprovalInput,
    ChecksResult,
    ClarifyInput,
    ClarifyResult,
    CleanupInput,
    DraftScenariosInput,
    DraftScenariosResult,
    FactoryGateInput,
    GuardInputs,
    GuardInputsRequest,
    NotifyInput,
    OpenPrInput,
    OpenPrResult,
    RedTeamInput,
    RedTeamResult,
    ResumeAgentInput,
    RunAgentInput,
    RunChecksInput,
    ServiceStationInput,
    ServiceStationResult,
    StationGateInput,
    StationGateResult,
    StationVisitRecord,
    TransitionRecord,
    WithdrawGateInput,
)

logger = logging.getLogger(__name__)

#: Default verification check set (spec: default_feature ``checks``).
DEFAULT_CHECKS = ("lint", "type_check", "tests", "coverage")

#: A station visit's stored outputs are at most this many bytes of JSON (spec K §4.3).
STATION_OUTPUTS_CAP = 16 * 1024
#: ``workflow_station_visit`` column widths; Postgres refuses a longer value, or a NUL.
_VISIT_WIDTHS = {"state": 64, "outcome": 48, "error_code": 64, "service_name": 64}

#: Seconds between activity heartbeats (the agent activity's heartbeat timeout is 120 s).
AGENT_HEARTBEAT_EVERY = 30.0
#: Seconds between two reads of a run parked for an external runner; below the heartbeat timeout.
PARKED_POLL_SECONDS = 15.0

#: An agent body holds its thread for the whole run, so agents get their own pool and
#: the short services (persist, guards, approvals) keep the loop's default one. Sized
#: to Temporal's default of 100 concurrent activities per worker.
_AGENT_THREADS = ThreadPoolExecutor(max_workers=100, thread_name_prefix="scf-agent")
#: Declared checks run whole test suites, so they too stay off the short services' pool.
_CHECK_THREADS = ThreadPoolExecutor(max_workers=100, thread_name_prefix="scf-checks")

_SUCCESS_STATES = {WorkflowState.MERGED.value, WorkflowState.CLOSED.value}
_STATUS_BY_STATE = {
    WorkflowState.NEEDS_HUMAN_INPUT.value: RunStatus.ESCALATED,
    WorkflowState.FAILED.value: RunStatus.FAILED,
    WorkflowState.CANCELLED.value: RunStatus.CANCELLED,
}

# Injected service callables (sync or async). Defaults keep the spine runnable.
GuardInputsFn = Callable[[GuardInputsRequest], GuardInputs]
#: True while the factory is paused for the run's repository or workspace (#610).
FactoryPausedFn = Callable[[FactoryGateInput], bool]
RunAgentFn = Callable[[RunAgentInput], AgentRunResultDTO]
ResumeAgentFn = Callable[[ResumeAgentInput], AgentRunResultDTO]
RunChecksFn = Callable[[RunChecksInput], ChecksResult]
OpenPrFn = Callable[[OpenPrInput], OpenPrResult]
NotifyFn = Callable[[NotifyInput], bool]
CleanupFn = Callable[[CleanupInput], bool]
#: The approval service is async; the injected callable may be sync or async
#: (the activity awaits an awaitable result).
ApprovalResult = uuid.UUID | PolicyApproval
ApprovalFn = Callable[[ApprovalInput], ApprovalResult | Awaitable[ApprovalResult]]
#: Withdraws a run's pending gate request; returns how many it withdrew (#614).
WithdrawGateFn = Callable[[WithdrawGateInput], int]
RedTeamFn = Callable[[RedTeamInput], RedTeamResult]
ClarifyFn = Callable[[ClarifyInput], ClarifyResult]
DraftScenariosFn = Callable[[DraftScenariosInput], DraftScenariosResult]
#: A service station's body, bound by catalog name (spec K §4.1).
ServiceFn = Callable[[ServiceStationInput], ServiceStationResult]
#: Opens or reads a human station's gate (spec K §4.2); sync or async.
StationGateFn = Callable[[StationGateInput], StationGateResult | Awaitable[StationGateResult]]


def _now() -> datetime:
    return datetime.now(UTC)


def _default_factory_paused(_: FactoryGateInput) -> bool:
    return False


def _default_guard_inputs(_: GuardInputsRequest) -> GuardInputs:
    # SOFT deps (F04/F05) absent → permissive defaults so the happy path runs.
    return GuardInputs(
        plan_required=False,
        preconditions={
            "repo_target_set": True,
            "policy_loaded": True,
            "skill_profile_set": True,
            "knowledge_synced": True,
        },
        ci_status_green=True,
        spec_validated=True,
    )


def _default_agent_result() -> AgentRunResultDTO:
    # SOFT dep (F06) absent → a parked, all-green result keeps the spine runnable.
    return AgentRunResultDTO(
        agent_run_id=uuid.uuid4(),
        status="succeeded",
        confidence=1.0,
        checks=dict.fromkeys(DEFAULT_CHECKS, True),
        branch_name=f"{BRANCH_PREFIX}/auto",
        head_commit_sha=None,
    )


def _default_run_agent(inp: RunAgentInput) -> AgentRunResultDTO:
    return _default_agent_result()


def _default_resume_agent(inp: ResumeAgentInput) -> AgentRunResultDTO:
    return _default_agent_result()


def _default_run_checks(_: RunChecksInput) -> ChecksResult:
    return ChecksResult(results=dict.fromkeys(DEFAULT_CHECKS, True))


def _default_open_pr(_: OpenPrInput) -> OpenPrResult:
    # A stand-in reports that no PR exists rather than inventing one.
    return OpenPrResult(pr_number=None, pr_url=None)


def _default_notify(_: NotifyInput) -> bool:
    return True


def _default_cleanup(_: CleanupInput) -> bool:
    return True


def _default_approval(_: ApprovalInput) -> uuid.UUID:
    return uuid.uuid4()


def _default_withdraw_gate(_: WithdrawGateInput) -> int:
    return 0


def _default_draft_scenarios(_: DraftScenariosInput) -> DraftScenariosResult:
    # No verifier wired: nothing is drafted, and the result says why (#258).
    return DraftScenariosResult(reason="verifier_not_configured")


def _default_clarify(_: ClarifyInput) -> ClarifyResult:
    return ClarifyResult()  # no clarifier wired: the question goes to a person (#625)


def _default_red_team(inp: RedTeamInput) -> RedTeamResult:
    # No adversary model / sandbox wired: the verdict is ``not_run``, never
    # ``survived`` (#174), and the human gate is reached unchanged. A real
    # deployment injects a red_team_fn that runs a heterogeneous adversary
    # against the candidate in a sandbox. The verdict construction is the shared,
    # engine-agnostic helper (V1 mints the same).
    return evaluate_red_team(inp, red_team_fn=None)


def _refuse(activity_name: str) -> Callable[[object], NoReturn]:
    """A service stand-in that refuses: the activity is not configured."""

    def _not_configured(_: object) -> NoReturn:
        raise ApplicationError(
            f"{activity_name} is not configured on this worker; refusing rather than "
            "reporting a result it did not produce (ADR-0007)",
            type="ActivityNotConfigured",
            non_retryable=True,
        )

    return _not_configured


class WorkflowActivities:
    """All Activity implementations, bound to a store + injected services.

    The bound methods are registered on the Temporal worker. Tests inject
    scriptable fakes to drive specific paths (failing checks, awaiting input, …)
    and pass ``allow_fakes=True`` for the services they leave out.
    """

    def __init__(
        self,
        *,
        store: WorkflowStore | None = None,
        guard_inputs_fn: GuardInputsFn | None = None,
        factory_paused_fn: FactoryPausedFn | None = None,
        run_agent_fn: RunAgentFn | None = None,
        resume_agent_fn: ResumeAgentFn | None = None,
        run_checks_fn: RunChecksFn | None = None,
        open_pr_fn: OpenPrFn | None = None,
        notify_fn: NotifyFn | None = None,
        cleanup_fn: CleanupFn | None = None,
        approval_fn: ApprovalFn | None = None,
        withdraw_gate_fn: WithdrawGateFn | None = None,
        red_team_fn: RedTeamFn | None = None,
        draft_scenarios_fn: DraftScenariosFn | None = None,
        clarify_fn: ClarifyFn | None = None,
        service_bodies: Mapping[str, ServiceFn] | None = None,
        open_station_gate_fn: StationGateFn | None = None,
        read_station_gate_fn: StationGateFn | None = None,
        allow_fakes: bool = False,
    ) -> None:
        def pick[I, O](
            fn: Callable[[I], O] | None, fake: Callable[[I], O], name: str
        ) -> Callable[[I], O]:
            if fn is not None:
                return fn
            return fake if allow_fakes else _refuse(name)

        self._store: WorkflowStore = store or InMemoryWorkflowStore()
        self._guard_inputs_fn = pick(
            guard_inputs_fn, _default_guard_inputs, "scf.load_guard_inputs"
        )
        self._factory_paused_fn = pick(
            factory_paused_fn, _default_factory_paused, "scf.factory_gate"
        )
        self._run_agent_fn = pick(run_agent_fn, _default_run_agent, "scf.run_agent")
        self._resume_agent_fn = pick(resume_agent_fn, _default_resume_agent, "scf.resume_agent")
        self._run_checks_fn = pick(run_checks_fn, _default_run_checks, "scf.run_checks")
        self._open_pr_fn = pick(open_pr_fn, _default_open_pr, "scf.open_pr_with_spec_traceability")
        self._notify_fn = pick(notify_fn, _default_notify, "scf.pause_and_notify")
        self._cleanup_fn = pick(cleanup_fn, _default_cleanup, "scf.cleanup_worktree")
        self._approval_fn = pick(approval_fn, _default_approval, "scf.create_approval")
        self._withdraw_gate_fn = pick(withdraw_gate_fn, _default_withdraw_gate, "scf.withdraw_gate")
        self._red_team_fn = pick(red_team_fn, _default_red_team, "scf.run_red_team_scan")
        self._draft_scenarios_fn = pick(
            draft_scenarios_fn, _default_draft_scenarios, "scf.draft_held_out_scenarios"
        )
        self._clarify_fn = pick(clarify_fn, _default_clarify, "scf.clarify")
        # No stand-in, even with fakes: an unbound service refuses (``not_configured``).
        self._service_bodies = dict(service_bodies or {})
        # Nor for a human gate: a stand-in decision would be one nobody made.
        self._open_station_gate_fn = open_station_gate_fn or _refuse("scf.open_station_gate")
        self._read_station_gate_fn = read_station_gate_fn or _refuse("scf.read_station_gate")

    @property
    def store(self) -> WorkflowStore:
        return self._store

    def register(self, *, legacy: bool = False) -> list[Callable[..., Awaitable[object]]]:
        """The bound activity methods to register on a worker.

        ``legacy`` returns them under their names before the rename (``forge.*``) instead,
        for the worker draining the old namespace until 0.2.0.
        """
        current: list[Callable[..., Awaitable[object]]] = [
            self.persist_transition,
            self.persist_station,
            self.load_guard_inputs,
            self.factory_gate,
            self.run_agent,
            self.resume_agent,
            self.run_checks,
            self.open_pr_with_spec_traceability,
            self.pause_and_notify,
            self.cleanup_worktree,
            self.create_approval,
            self.withdraw_gate,
            self.run_red_team_scan,
            self.draft_held_out_scenarios,
            self.clarify,
            self.run_service_station,
            self.open_station_gate,
            self.read_station_gate,
        ]
        return [_legacy_alias(fn) for fn in current] if legacy else current

    # -- projection writer (idempotent) ----------------------------------- #

    @activity.defn(name="scf.persist_transition")
    async def persist_transition(self, rec: TransitionRecord) -> int:
        return await _heartbeating(self._persist, rec, {"phase": "persist"})

    def _persist(self, rec: TransitionRecord) -> int:
        run = self._store.get(rec.workflow_run_id)
        if run.status is RunStatus.FAILED and run.context.get("start_error"):
            # The engine gave up on this start; an orphaned workflow must not revive the row.
            logger.warning(
                "run %s failed to start; not recording %s -> %s",
                rec.workflow_run_id,
                rec.from_state,
                rec.to_state,
            )
            return 0
        transitions: list[dict[str, object]] = list(run.context.get("transitions", []))
        for existing in transitions:
            if existing.get("idempotency_key") == rec.idempotency_key:
                seq = existing["sequence"]  # at-least-once no-op
                assert isinstance(seq, int)  # always written as an int below
                return seq

        sequence = len(transitions) + 1
        transitions.append(
            {
                "sequence": sequence,
                "from_state": str(rec.from_state),
                "to_state": str(rec.to_state),
                "event": rec.event,
                "guard_results": dict(rec.guard_results),
                "effects_dispatched": list(rec.effects_dispatched),
                "record": rec.record,
                "actor": rec.actor,
                "skill": rec.skill,
                "payload": dict(rec.payload),
                "idempotency_key": rec.idempotency_key,
                # When a run paused for a person and was resumed (#611).
                "at": _now().isoformat(),
            }
        )
        run.context["transitions"] = transitions
        run.context["retry_count"] = run.context.get("retry_count", 0)
        run.current_state = str(rec.to_state)
        run.context["last_event"] = rec.event
        if rec.temporal_run_id:
            run.context["temporal_run_id"] = rec.temporal_run_id
        _apply_status(run, str(rec.to_state), rec.run_status)
        self._store.update(run)
        return sequence

    @activity.defn(name="scf.persist_station")
    async def persist_station(self, rec: StationVisitRecord) -> str:
        """Record one station visit and mirror it into the run's context (spec K §4.3, §4.11).

        An idempotent upsert by the visit id whose status only moves forward, so a
        late retry of ``running`` never undoes ``succeeded``. Outputs and the error
        message are redacted, and outputs are capped at 16 KiB. The run's state and
        status stay ``persist_transition``'s. Returns the visit id.
        """
        return await _heartbeating(self._persist_station, rec, {"phase": "persist_station"})

    def _persist_station(self, rec: StationVisitRecord) -> str:
        store = self._store
        if not isinstance(store, StationVisitStore):
            _refuse("scf.persist_station")(rec)
        unfit = [
            name
            for name, width in _VISIT_WIDTHS.items()
            if (value := getattr(rec, name)) and (len(value) > width or "\x00" in value)
        ]
        if rec.status not in STATION_STATUS_RANK or rec.kind not in STATION_KINDS or unfit:
            # Every retry would fail the same way, so fail now.
            raise ApplicationError(
                f"station visit not recordable: kind {rec.kind!r}, status {rec.status!r}, "
                f"unfit fields {unfit}",
                type="InvalidStationVisit",
                non_retryable=True,
            )
        error = _text(redact_secrets(rec.error_message)) if rec.error_message else None
        store.save_station_visit(
            replace(rec, outputs=_station_outputs(rec.outputs), error_message=error)
        )
        run = store.get(rec.workflow_run_id)
        _mirror_visits(run, store.list_station_visits(rec.workflow_run_id))
        store.update(run)
        return str(station_visit_id(rec.workflow_run_id, rec.state, rec.visit))

    # -- IO-bound guard resolution ---------------------------------------- #

    @activity.defn(name="scf.load_guard_inputs")
    async def load_guard_inputs(self, req: GuardInputsRequest) -> GuardInputs:
        return await _heartbeating(self._guard_inputs_fn, req, {"phase": "guard_inputs"})

    @activity.defn(name="scf.factory_gate")
    async def factory_gate(self, inp: FactoryGateInput) -> None:
        """Return once the run may enter its next station; raise while it may not (#610).

        The workflow retries without limit, so a paused run waits in this activity and
        its history does not grow.
        """
        if await _heartbeating(self._factory_paused_fn, inp, {"phase": "factory_gate"}):
            raise ApplicationError(
                "the factory is paused; the run waits here until a person resumes it",
                type="FactoryPaused",
                category=ApplicationErrorCategory.BENIGN,  # expected: no error log per try
            )

    # -- agent (F06 LangGraph), heartbeating ------------------------------ #

    @activity.defn(name="scf.run_agent")
    async def run_agent(self, inp: RunAgentInput) -> AgentRunResultDTO:
        """Run the agent; one parked for an external runner is asked for until it ended (#264).

        No thread is held between two reads, and the workflow's timeout on this activity
        bounds the wait whatever happens to the run.
        """
        while True:
            result = await _heartbeating(
                self._run_agent_fn,
                inp,
                {"phase": "executing", "attempt": inp.attempt},
                executor=_AGENT_THREADS,
            )
            if result.status != "parked":
                return result
            await asyncio.sleep(PARKED_POLL_SECONDS)

    @activity.defn(name="scf.resume_agent")
    async def resume_agent(self, inp: ResumeAgentInput) -> AgentRunResultDTO:
        return await _heartbeating(
            self._resume_agent_fn,
            inp,
            {"phase": "resuming", "attempt": inp.attempt},
            executor=_AGENT_THREADS,
        )

    # -- verification (F08), PR (F03/F08) --------------------------------- #

    @activity.defn(name="scf.run_checks")
    async def run_checks(self, inp: RunChecksInput) -> ChecksResult:
        return await _heartbeating(
            self._run_checks_fn, inp, {"phase": "checks"}, executor=_CHECK_THREADS
        )

    @activity.defn(name="scf.open_pr_with_spec_traceability")
    async def open_pr_with_spec_traceability(self, inp: OpenPrInput) -> OpenPrResult:
        return await _heartbeating(self._open_pr_fn, inp, {"phase": "open_pr"})

    # -- notifications (F16) + approvals (F36) ---------------------------- #

    @activity.defn(name="scf.pause_and_notify")
    async def pause_and_notify(self, inp: NotifyInput) -> bool:
        return await _heartbeating(self._notify_fn, inp, {"phase": "notify"})

    @activity.defn(name="scf.create_approval")
    async def create_approval(self, inp: ApprovalInput) -> str:
        result = await _heartbeating(self._approval_fn, inp, {"phase": "approval"})
        # The activity's wire type stays a string so old UUID results replay unchanged.
        return result.model_dump_json() if isinstance(result, PolicyApproval) else str(result)

    @activity.defn(name="scf.withdraw_gate")
    async def withdraw_gate(self, inp: WithdrawGateInput) -> int:
        return await asyncio.to_thread(self._withdraw_gate_fn, inp)  # DB work blocks

    # -- red-team gate (heterogeneous adversary, sandboxed) --------------- #

    @activity.defn(name="scf.draft_held_out_scenarios")
    async def draft_held_out_scenarios(self, inp: DraftScenariosInput) -> DraftScenariosResult:
        """A verifier on another model family drafts held-out scenarios (#258).

        Runs an agent, so it heartbeats on the agents' pool.
        """
        details = {"phase": "draft_held_out_scenarios", "workflow_run_id": str(inp.workflow_run_id)}
        return await _heartbeating(self._draft_scenarios_fn, inp, details, executor=_AGENT_THREADS)

    @activity.defn(name="scf.clarify")
    async def clarify(self, inp: ClarifyInput) -> ClarifyResult:
        """A read-only agent answers the builder's question, if it can (#625)."""
        details = {"phase": "clarify", "attempt": inp.attempt}
        return await _heartbeating(self._clarify_fn, inp, details, executor=_AGENT_THREADS)

    @activity.defn(name="scf.run_red_team_scan")
    async def run_red_team_scan(self, inp: RedTeamInput) -> RedTeamResult:
        """Attack the candidate change; return a block/survive verdict.

        Idempotent on ``inp.idempotency_key``: the injected ``red_team_fn`` runs
        the (heterogeneous, sandboxed) adversary and records the verdict; the
        default is ``not_run``, never a pass, so the spine runs with no
        adversary/sandbox wired (#174). Persisting the ``RedTeamRecord`` +
        emitting the ``redteam.survived`` audit event is the recorder's job inside
        ``red_team_fn`` (real wiring);
        the pure verdict returned here drives the deterministic routing.
        """
        details = {"phase": "red_team", "idempotency_key": inp.idempotency_key}
        return await _heartbeating(self._red_team_fn, inp, details)

    # -- line service stations (spec K §4.2) ------------------------------ #

    @activity.defn(name="scf.run_service_station")
    async def run_service_station(self, inp: ServiceStationInput) -> ServiceStationResult:
        """Run the body bound to ``inp.name``; an unbound name refuses (``not_configured``).

        Only the outputs the catalog declares, of their declared type, are kept.
        """
        # An input scheduled before the rename may name a ``forge.*`` service.
        inp = replace(inp, name=canonical_service(inp.name))
        body = self._service_bodies.get(inp.name) or _refuse(inp.name)
        details = {"phase": "service_station", "service": inp.name}
        result = await _heartbeating(body, inp, details, executor=_CHECK_THREADS)
        entry = SERVICE_CATALOG.get(inp.name)
        declared = entry.outputs if entry else {}
        result.outputs = {
            k: v
            for k, v in result.outputs.items()
            if k in declared and isinstance(v, declared[k][0])
        }
        return result

    # -- line human stations (spec K §4.2) -------------------------------- #

    @activity.defn(name="scf.open_station_gate")
    async def open_station_gate(self, inp: StationGateInput) -> StationGateResult:
        """Open the visit's approval request, or return the one it has in any status."""
        return await _heartbeating(self._open_station_gate_fn, inp, {"phase": "open_gate"})

    @activity.defn(name="scf.read_station_gate")
    async def read_station_gate(self, inp: StationGateInput) -> StationGateResult:
        """Read the visit's request and decisions; past the deadline, expire it if pending."""
        return await _heartbeating(self._read_station_gate_fn, inp, {"phase": "read_gate"})

    # -- compensation ----------------------------------------------------- #

    @activity.defn(name="scf.cleanup_worktree")
    async def cleanup_worktree(self, inp: CleanupInput) -> bool:
        return await asyncio.to_thread(self._cleanup_fn, inp)  # git + DB work blocks


def _legacy_alias(fn: Callable[..., Awaitable[object]]) -> Callable[..., Awaitable[object]]:
    """``fn`` as an activity under its pre-rename name, with the same argument types."""
    name = activity._Definition.must_from_callable(fn).name or fn.__name__

    @functools.wraps(fn, updated=())  # not __dict__: it holds fn's own definition
    async def alias(*args: Any) -> object:
        return await fn(*args)

    return activity.defn(name=legacy_name(name))(alias)


async def _heartbeating[I, O](
    fn: Callable[[I], O | Awaitable[O]],
    inp: I,
    details: Mapping[str, object],
    *,
    executor: Executor | None = None,
) -> O:
    """Run a service off the event loop, heartbeating until it returns.

    Services block (git, the database, a model loop); on the loop they would stall
    the heartbeats, so a long one outlives its heartbeat timeout. An activity cancel
    (delivered through the heartbeat) cancels this coroutine instead of waiting.
    """

    def call() -> O:
        result = fn(inp)
        if inspect.isawaitable(result):  # an async service gets its own loop in this thread
            return asyncio.run(_awaited(result))
        return result

    # shortcut: a cancelled service thread runs to completion, until services take a cancel token
    loop = asyncio.get_running_loop()
    context = contextvars.copy_context()
    if activity.in_activity():
        context.run(_ACTIVITY_LOOP.set, loop)
    # ``executor=None`` is the loop's default pool, as ``asyncio.to_thread`` uses.
    work = loop.run_in_executor(executor, context.run, call)
    while True:
        if activity.in_activity():  # tests call some activities directly
            activity.heartbeat(details)
        done, _ = await asyncio.wait({work}, timeout=AGENT_HEARTBEAT_EVERY)
        if done:
            return work.result()


async def _awaited[O](result: Awaitable[O]) -> O:
    return await result


#: The loop of the activity whose service body runs on this thread (``_heartbeating``).
_ACTIVITY_LOOP: contextvars.ContextVar[asyncio.AbstractEventLoop | None] = contextvars.ContextVar(
    "scf_activity_loop", default=None
)


def heartbeat_from_service(*details: object) -> None:
    """Heartbeat the activity a service body runs in, from the body's own thread.

    An async activity heartbeats on its event loop only, so the call is handed to it.
    Outside an activity it does nothing.
    """
    loop = _ACTIVITY_LOOP.get()
    if loop is not None:
        loop.call_soon_threadsafe(activity.heartbeat, *details)


def service_cancelled() -> bool:
    """True once the activity a service body runs in was asked to stop."""
    return activity.in_activity() and activity.is_cancelled()


def _text(value: str) -> str:
    """``value`` as Postgres text and JSONB take it: NUL and lone surrogates escaped."""
    return value.encode("utf-8", "backslashreplace").decode().replace("\x00", "\\x00")


def _redacted(value: Any) -> Any:
    """``value`` with secrets masked, as the history codec masks them in its JSON text."""
    if isinstance(value, str):
        return _text(redact_secrets(value))
    if isinstance(value, list):
        return [_redacted(item) for item in value]
    if isinstance(value, dict):
        # A key the codec's ``key=value`` pattern names (``token``, ``db_password``, ...).
        return {
            _text(str(k)): REDACTED if redact_secrets(f"{k}=x") != f"{k}=x" else _redacted(v)
            for k, v in value.items()
        }
    return value


def _station_outputs(outputs: dict[str, Any]) -> dict[str, Any]:
    redacted: dict[str, Any] = _redacted(outputs)
    # The UTF-8 bytes stored, not the ASCII-escaped JSON six times the size.
    text = json.dumps(redacted, default=str, ensure_ascii=False)
    size = len(text.encode("utf-8", "surrogatepass"))
    return redacted if size <= STATION_OUTPUTS_CAP else {"truncated": True, "bytes": size}


def _mirror_visits(run: WorkflowRun, visits: list[StationVisitRecord]) -> None:
    """Rebuild the run's ``outputs``, ``spend`` and ``parked`` from all its visits.

    Rebuilt rather than added to, so a retried or late report never counts twice.
    """
    latest: dict[str, StationVisitRecord] = {}
    for v in visits:
        if v.state not in latest or v.visit > latest[v.state].visit:
            latest[v.state] = v
    run.context["outputs"] = {state: v.outputs for state, v in latest.items()}
    run.context["spend"] = {
        "tokens": sum(v.tokens_used for v in visits),
        "usd": round(sum(v.cost_usd or 0.0 for v in visits if v.priced), 4),
        "unpriced_tokens": sum(v.tokens_used for v in visits if not v.priced),
    }
    parked = [v for v in latest.values() if v.status == "parked"]
    if parked:
        run.context["parked"] = {
            "state": parked[-1].state,
            "visit": parked[-1].visit,
            "reason": parked[-1].outcome,
        }
    else:
        run.context.pop("parked", None)


def _apply_status(run: WorkflowRun, new_state: str, run_status: str | None = None) -> None:
    if run_status is not None:
        # Station runs (spec K §4.2): the line's terminals set the status.
        run.status = RunStatus(run_status)
        if run.status in (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED):
            run.completed_at = _now()
    elif new_state in _SUCCESS_STATES:
        run.status = RunStatus.SUCCEEDED
        run.completed_at = _now()
    elif new_state in _STATUS_BY_STATE:
        run.status = _STATUS_BY_STATE[new_state]
        if run.status in (RunStatus.FAILED, RunStatus.CANCELLED):
            run.completed_at = _now()
    else:
        run.status = RunStatus.RUNNING


__all__ = [
    "AGENT_HEARTBEAT_EVERY",
    "DEFAULT_CHECKS",
    "STATION_OUTPUTS_CAP",
    "ApprovalFn",
    "ServiceFn",
    "StationGateFn",
    "WorkflowActivities",
]
