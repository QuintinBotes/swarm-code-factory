"""Typed payloads for the Temporal feature workflow + activities (F25).

Pure dataclasses (no IO) so they import cleanly inside the workflow determinism
sandbox *and* in the activity worker. Serialized by the pydantic data converter
(handles ``UUID`` / ``WorkflowState`` StrEnum / ``datetime``) and then wrapped by
the :class:`RedactingEncryptionCodec` before they ever reach Temporal history.

Events are plain DSL tokens (``str``) — the foundation's ``WorkflowEngine.transition``
takes ``event: str`` and the ``default_feature`` DSL keys transitions on those
tokens, so F25 conforms rather than inventing a ``WorkflowEventType`` enum.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from scf_contracts import WorkflowState

# The Red-Team gate payloads + verdict constants moved to the engine-agnostic
# ``scf_workflow.red_team_gate`` (Task 20 — V1 gate parity); re-exported here
# unchanged so every Temporal import path keeps working byte-identically.
from scf_workflow.red_team_gate import (
    REDTEAM_BLOCKED,
    REDTEAM_NOT_RUN,
    REDTEAM_SURVIVED,
    RedTeamInput,
    RedTeamResult,
)

# -- canonical human/agent gate event tokens (subset of the DSL vocabulary) -- #
EVENT_SPEC_APPROVED = "spec_approved_by_human"
EVENT_SPEC_CHANGES = "spec_changes_requested"
EVENT_PLAN_APPROVED = "plan_approved_by_human"
EVENT_REVIEW_APPROVED = "review_approved_by_human"
#: A person with write access requested changes on the run's pull request (#387).
EVENT_CHANGES_REQUESTED = "changes_requested"
EVENT_RESUME = "resume"
EVENT_CANCEL = "cancel"
#: The control event of a run whose pull request was integrated outside its gate (#614).
EVENT_CHANGE_INTEGRATED = "change_integrated"
#: The control event that ends a run whose target asked for a branch only (#931).
EVENT_BRANCH_DELIVERED = "branch_delivered"
#: The control event of a run with no plan, whose plan gate the spec's approval covers.
EVENT_PLAN_GATE_SKIPPED = "plan_gate_skipped"


@dataclass
class RetryPolicyDTO:
    max_retries: int = 3
    backoff: str = "exponential"
    initial_delay_seconds: int = 30


@dataclass
class EscalationPolicyDTO:
    confidence_threshold: float = 0.72
    on_low_confidence: str = "pause_and_notify"
    on_policy_conflict: str = "escalate_to_admin"


@dataclass
class WorkflowParams:
    """Start argument for ``FeatureWorkflow.run``."""

    workflow_run_id: uuid.UUID
    task_id: uuid.UUID
    workspace_id: uuid.UUID
    definition_name: str = "default_feature"
    definition_version: str = "1"
    execution_mode: str = "single_agent"
    retry_policy: RetryPolicyDTO = field(default_factory=RetryPolicyDTO)
    escalation_policy: EscalationPolicyDTO = field(default_factory=EscalationPolicyDTO)
    # Who started the run (an issue's label sender, say); the run's first transition
    # names them. Defaulted, so histories recorded before it replay unchanged.
    started_by: str = "system"
    # The check activity's time limit (#172); defaulted so recorded histories replay.
    checks_timeout_seconds: int = 7_200
    # How many times a reviewer's requested changes send the run back to work (#387).
    max_revisions: int = 2


@dataclass
class StationParams:
    """Start argument for ``StationWorkflow.run`` (spec K §4.2).

    The revision's text rides in the params, so a run never reads its definition
    from the database and a later publish never reaches it.
    """

    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID
    task_id: uuid.UUID
    definition_revision_id: uuid.UUID
    dsl_yaml: str
    #: The task's ``key``, ``title``, ``description`` and (one target only) ``repo``.
    task: dict[str, str] = field(default_factory=dict)
    trigger: dict[str, Any] = field(default_factory=dict)
    #: Set only by a continue-as-new during a human station's wait (#347).
    carry: StationCarry | None = None


@dataclass
class ServiceStationInput:
    """Argument to ``scf.run_service_station``: one service station visit."""

    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID
    name: str
    idempotency_key: str
    params: dict[str, Any] = field(default_factory=dict)
    inputs: dict[str, Any] = field(default_factory=dict)


@dataclass
class ServiceStationResult:
    outcome: str = "succeeded"
    outputs: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    error_message: str | None = None


@dataclass
class StationGateInput:
    """Argument to ``scf.open_station_gate`` and ``scf.read_station_gate`` (spec K §4.2).

    It names the visit; the activities find its gate by the visit, never by an id
    a Signal carried.
    """

    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID
    state: str
    visit: int
    gate: str  # spec | plan | pr
    expires_at: datetime
    required_approvals: int = 1
    summary: str = ""
    #: ``read_station_gate`` only: the deadline passed, so a gate still pending expires.
    expire: bool = False


@dataclass
class StationGateResult:
    approval_request_id: uuid.UUID
    status: str  # pending | approved | rejected | changes_requested | expired
    #: ``user:<id>`` of whoever decided a decided gate.
    actor: str | None = None


@dataclass
class WorkflowEventPayload:
    """An Update/Signal argument carrying a human/agent gate decision."""

    type: str
    payload: dict[str, Any] = field(default_factory=dict)
    actor: str = "system"
    confidence: float | None = None
    idempotency_key: str | None = None


@dataclass
class WorkflowResult:
    final_state: WorkflowState
    transition_count: int
    failure_reason: str | None = None


@dataclass
class TransitionRecord:
    """One append-only transition the ``persist_transition`` activity records."""

    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID
    # Open strings (spec K §4.3): feature runs pass ``WorkflowState`` members,
    # which serialize to the same JSON strings, so older payloads still load.
    from_state: str
    to_state: str
    event: str
    idempotency_key: str
    guard_results: dict[str, bool] = field(default_factory=dict)
    effects_dispatched: list[str] = field(default_factory=list)
    record: str | None = None
    actor: str = "system"
    skill: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    temporal_run_id: str | None = None
    #: Station runs only (spec K §4.2): the run status their terminal sets.
    run_status: str | None = None


@dataclass
class StationVisitRecord:
    """One station visit the ``persist_station`` activity upserts (spec K §4.3).

    The visit's id is ``station_visit_id(workflow_run_id, state, visit)``. The field
    names are the ``workflow_station_visit`` columns'.
    """

    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID
    definition_revision_id: uuid.UUID
    state: str
    visit: int
    kind: str  # agent | service | human
    status: str  # running | waiting | succeeded | failed | parked | cancelled
    outcome: str | None = None
    outputs: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    error_message: str | None = None
    service_name: str | None = None
    agent_run_id: uuid.UUID | None = None
    approval_request_id: uuid.UUID | None = None
    tokens_used: int = 0
    #: ``None`` while running or when the model is unpriced.
    cost_usd: float | None = None
    priced: bool = False


@dataclass
class StationCarry:
    """A line run's state carried into its next execution by continue-as-new (#347).

    The run continues only while a human station waits, so it always carries that
    visit and its open gate; the new execution resumes the wait without reopening it.
    """

    state: str
    seq: int
    tokens: int
    waiting: StationVisitRecord
    gate: StationGateInput
    visits: dict[str, int] = field(default_factory=dict)
    limits: dict[str, int] = field(default_factory=dict)
    outputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    flags: dict[str, bool] = field(default_factory=dict)
    input: dict[str, str] = field(default_factory=dict)


@dataclass
class FactoryGateInput:
    """Ask whether the factory lets this run enter its next station (#610)."""

    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID


@dataclass
class GuardInputsRequest:
    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID
    phase: str  # "admission" | "plan" | "execute" | "merge"


@dataclass
class GuardInputs:
    """IO-resolved guard data the workflow then evaluates deterministically."""

    plan_required: bool = True
    #: Why no plan gate opens and which spec approval covers it; ``None`` opens the gate.
    #: ``plan_required`` stays true beside it, so a worker that cannot read this opens it.
    plan_skip: dict[str, str] | None = None
    preconditions: dict[str, bool] = field(default_factory=dict)
    ci_status_green: bool | None = None
    spec_validated: bool | None = None
    #: What the run's repository lacks for an unattended run, each ``{code, detail}`` (#609).
    gaps: list[dict[str, str]] = field(default_factory=list)


@dataclass
class RunAgentInput:
    workflow_run_id: uuid.UUID
    task_id: uuid.UUID
    workspace_id: uuid.UUID
    attempt: int
    idempotency_key: str
    # Station runs only (spec K §4.2); feature runs leave them unset.
    station_visit_id: uuid.UUID | None = None
    role: str | None = None
    skill_profile: str | None = None
    objective: str | None = None
    context_template: str | None = None
    model: str | None = None
    max_tokens: int | None = None
    #: The names the station's final ``DECISION:`` line may carry; none means ``succeeded``.
    decisions: list[str] | None = None
    # A revision (#387): the review that requested changes, from the event payload.
    review: dict[str, Any] | None = None


@dataclass
class ResumeAgentInput:
    workflow_run_id: uuid.UUID
    task_id: uuid.UUID
    workspace_id: uuid.UUID
    agent_run_id: uuid.UUID | None
    attempt: int
    idempotency_key: str
    #: The person's input when a parked station resumes (spec K §4.2).
    input: str | None = None


@dataclass
class AgentRunResultDTO:
    """Projection of the F06 agent result relevant to the FSM spine."""

    agent_run_id: uuid.UUID
    #: succeeded | failed | awaiting_input | cancelled; ``parked`` only between the service and
    #: the ``scf.run_agent`` activity, which asks again, so no history holds it (#264).
    status: str
    confidence: float = 1.0
    needs_human_reason: str | None = None
    checks: dict[str, bool] = field(default_factory=dict)
    branch_name: str | None = None
    head_commit_sha: str | None = None
    # Station runs (spec K §4.2): spend, and the agent's closed-set decision.
    tokens_used: int = 0
    cost_usd: float | None = None
    priced: bool = False
    decision: str | None = None
    #: The agent station's ``summary_ref`` output (spec K §4.1); absent from older histories.
    summary_ref: str | None = None
    #: The ``RunStopReason`` of a run that did not succeed (#625); absent from older histories.
    stop_reason: str | None = None


@dataclass
class RunChecksInput:
    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID
    attempt: int
    idempotency_key: str
    # Set by the activity itself: which one of a run's several repositories (#381).
    repository: str | None = None


@dataclass
class ChecksResult:
    results: dict[str, bool] = field(default_factory=dict)
    #: Set when the change cannot be judged without a person, such as
    #: ``reviewer_not_configured`` (#173). Absent from older histories.
    pause_reason: str | None = None

    @property
    def all_passed(self) -> bool:
        return bool(self.results) and all(self.results.values())


@dataclass
class OpenPrInput:
    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID
    branch_name: str | None
    idempotency_key: str
    # A revision (#387): the review it answers, so the run replies to it once.
    review: dict[str, Any] | None = None
    # The attempt whose commit is delivered; unset in histories recorded before it.
    attempt: int | None = None
    # Set by the activity itself: which one of a run's several repositories (#381).
    repository: str | None = None


@dataclass
class OpenPrResult:
    pr_number: int | None = None
    pr_url: str | None = None
    # ``branch`` when the target asked for its branch and no pull request (#931).
    # Older histories carry no field, so they replay as a pull request.
    delivery: Literal["pull_request", "branch"] = "pull_request"


@dataclass
class ApprovalInput:
    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID
    task_id: uuid.UUID
    gate: str  # spec | plan | pr
    summary: str | None = None
    idempotency_key: str = ""


@dataclass
class WithdrawGateInput:
    """A gate request the run no longer waits for, and why (#614)."""

    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID
    gate: str
    reason: str
    actor: str = "system"


@dataclass
class ChangeIntegrated:
    """A run's pull request was integrated outside its ``pr`` gate (#614)."""

    reason: str  # integrated_by_policy | integrated_by_person | integrated_on_host
    actor: str = "system"
    details: dict[str, Any] = field(default_factory=dict)


# (RedTeamInput / RedTeamResult / REDTEAM_* are re-exported from the
# engine-agnostic ``scf_workflow.red_team_gate`` — see the import block.)


@dataclass
class NotifyInput:
    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID
    reason: str
    kind: str = "pause_and_notify"  # pause_and_notify | escalate_to_admin
    idempotency_key: str = ""


@dataclass
class DraftScenariosInput:
    """Argument to the held-out scenario drafting step before the spec gate (#258)."""

    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID
    task_id: uuid.UUID
    idempotency_key: str = ""


@dataclass
class DraftScenariosResult:
    """The drafted scenarios' ids; ``reason`` names why none were drafted.

    Never the scenarios' content: only their ids reach the workflow history.
    """

    scenario_ids: list[str] = field(default_factory=list)
    reason: str | None = None


@dataclass
class ClarifyInput:
    """Argument to the clarifier, which reads the question an attempt stopped on (#625)."""

    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID
    agent_run_id: uuid.UUID
    attempt: int
    idempotency_key: str


@dataclass
class ClarifyResult:
    """Whether it found an answer; the answer itself stays out of the workflow history."""

    answered: bool = False


@dataclass
class CleanupInput:
    workflow_run_id: uuid.UUID
    workspace_id: uuid.UUID
    reason: str = "cancelled"
    idempotency_key: str = ""
    # Who cancelled the run; the run's still-open gate requests expire as them.
    actor: str = "system"


__all__ = [
    "EVENT_BRANCH_DELIVERED",
    "EVENT_CANCEL",
    "EVENT_CHANGES_REQUESTED",
    "EVENT_CHANGE_INTEGRATED",
    "EVENT_PLAN_APPROVED",
    "EVENT_PLAN_GATE_SKIPPED",
    "EVENT_RESUME",
    "EVENT_REVIEW_APPROVED",
    "EVENT_SPEC_APPROVED",
    "EVENT_SPEC_CHANGES",
    "REDTEAM_BLOCKED",
    "REDTEAM_NOT_RUN",
    "REDTEAM_SURVIVED",
    "AgentRunResultDTO",
    "ApprovalInput",
    "ChangeIntegrated",
    "ChecksResult",
    "ClarifyInput",
    "ClarifyResult",
    "CleanupInput",
    "DraftScenariosInput",
    "DraftScenariosResult",
    "EscalationPolicyDTO",
    "FactoryGateInput",
    "GuardInputs",
    "GuardInputsRequest",
    "NotifyInput",
    "OpenPrInput",
    "OpenPrResult",
    "RedTeamInput",
    "RedTeamResult",
    "ResumeAgentInput",
    "RetryPolicyDTO",
    "RunAgentInput",
    "RunChecksInput",
    "ServiceStationInput",
    "ServiceStationResult",
    "StationCarry",
    "StationGateInput",
    "StationGateResult",
    "StationParams",
    "StationVisitRecord",
    "TransitionRecord",
    "WithdrawGateInput",
    "WorkflowEventPayload",
    "WorkflowParams",
    "WorkflowResult",
]
