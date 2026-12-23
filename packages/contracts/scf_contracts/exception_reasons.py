"""Why work waits on a person: one typed reason for every pause in the factory (#625).

The places that stop a run keep writing their own short code, as a run's transitions,
its agent's result and the inbox already hold it. :func:`reason_for` maps each code to
the one :class:`ExceptionReason` people see, and :attr:`ExceptionReason.pages` says
whether it wakes someone or waits in the inbox and the digest. A new code goes into
:data:`REASON_BY_CODE`; a test walks the pause sites and fails on one that is missing.
"""

from __future__ import annotations

import enum
from collections.abc import Iterator, Mapping
from typing import Any

from scf_contracts.run_context import CHECKS_KEY, POLICY_HELD_KEY, PRECONDITIONS_UNMET_KEY

__all__ = [
    "REASON_BY_CODE",
    "SECURITY_CHECKS",
    "ExceptionReason",
    "agent_run_reason",
    "held_reason",
    "reason_for",
    "run_reasons",
]


class ExceptionReason(enum.StrEnum):
    """What a person is needed for."""

    # A decision a person makes.
    #: A person paused the factory; whether to resume is theirs to decide (#610).
    FACTORY_PAUSED = "factory_paused"
    APPROVAL = "approval"
    DEPLOY_APPROVAL = "deploy_approval"
    HELD_ACTION = "held_action"
    APPROVAL_EXPIRED = "approval_expired"
    CHANGES_REQUESTED = "changes_requested"
    SPEC_QUESTION = "spec_question"
    #: A fact that an approved spec rests on says something else now (#775).
    SPEC_FACT_CHANGED = "spec_fact_changed"
    #: The facts behind a spec's approval could not be recorded yet (#775).
    SPEC_FACTS_UNRECORDED = "spec_facts_unrecorded"
    #: A repository meets the bar for more autonomy; only an admin raises it (#624).
    AUTONOMY_PROPOSAL = "autonomy_proposal"
    #: Suggestions for the world model wait for a decision (#771).
    WORLD_REVIEW = "world_review"
    NEEDS_HUMAN_INPUT = "needs_human_input"
    # A change nobody can vouch for.
    REVIEWER_UNAVAILABLE = "reviewer_unavailable"
    RED_TEAM_NOT_RUN = "red_team_not_run"
    COULD_NOT_VERIFY = "could_not_verify"
    TESTS_WEAKENED = "tests_weakened"
    OUT_OF_SCOPE = "out_of_scope"
    NO_TESTS_COMMAND = "no_tests_command"
    UNPROVEN = "unproven"
    MERGE_CONFLICT = "merge_conflict"
    POLICY_DENIED = "policy_denied"
    # Work that used up what it was given.
    RETRY_LIMIT = "retry_limit"
    REVISION_LIMIT = "revision_limit"
    #: A repair run's attempts are spent (#629, which is not built yet).
    REPAIR_LIMIT = "repair_limit"
    RUN_LIMIT = "run_limit"
    SPEND_CAP = "spend_cap"
    #: A knowledge source reached its daily limit, or keeps failing to sync (#771).
    WORLD_ALERT = "world_alert"
    # Work that broke, or could not start.
    NOT_READY = "not_ready"
    RUN_FAILED = "run_failed"
    INCIDENT = "incident"
    # These page someone.
    SECURITY_FINDING = "security_finding"
    CANARY_RESTORE_FAILED = "canary_restore_failed"
    #: The factory is stopped for every workspace (#610).
    KILL_SWITCH = "kill_switch"
    #: A repository lost its autonomy (#624).
    FUSE_TRIPPED = "fuse_tripped"
    #: A scheduled benchmark fell beyond its margin below the baseline (#627).
    BENCHMARK_REGRESSION = "benchmark_regression"
    #: A background task failed with no retry left (#950).
    TASK_FAILED = "task_failed"

    @property
    def pages(self) -> bool:
        """Whether it wakes someone; any other waits in the inbox and the digest."""
        return self in _PAGES


_R = ExceptionReason
_PAGES = frozenset(
    {
        _R.SECURITY_FINDING,
        _R.CANARY_RESTORE_FAILED,
        _R.KILL_SWITCH,
        _R.FUSE_TRIPPED,
        _R.BENCHMARK_REGRESSION,
        _R.TASK_FAILED,
    }
)

#: The gates whose finding in a change is a security finding (#187).
SECURITY_CHECKS = frozenset({"secret_scan", "dependency_check", "sast"})

#: Every code a pause site writes: the part before ``:`` of a recorded reason, the event
#: that stopped a run, a line station's outcome, or an agent run's ``RunStopReason``.
REASON_BY_CODE: dict[str, ExceptionReason] = {
    # The check steps of a governed run.
    "could_not_verify": _R.COULD_NOT_VERIFY,
    "held_out_test_hooks_changed": _R.COULD_NOT_VERIFY,
    "no_tests_command": _R.NO_TESTS_COMMAND,
    "out_of_scope": _R.OUT_OF_SCOPE,
    "tests_weakened": _R.TESTS_WEAKENED,
    "reviewer_family_unknown": _R.REVIEWER_UNAVAILABLE,
    "reviewer_not_configured": _R.REVIEWER_UNAVAILABLE,
    "reviewer_same_family": _R.REVIEWER_UNAVAILABLE,
    "reviewer_unavailable": _R.REVIEWER_UNAVAILABLE,
    "reviewer_unsure": _R.NEEDS_HUMAN_INPUT,
    "verifier_unsure": _R.NEEDS_HUMAN_INPUT,
    "verifier_not_configured": _R.REVIEWER_UNAVAILABLE,
    "verifier_unavailable": _R.REVIEWER_UNAVAILABLE,
    "red_team_failed": _R.RED_TEAM_NOT_RUN,
    "red_team_not_configured": _R.RED_TEAM_NOT_RUN,
    "red_team_off": _R.RED_TEAM_NOT_RUN,
    "red_team_required_by_risk_class": _R.RED_TEAM_NOT_RUN,
    "red_team_same_family": _R.RED_TEAM_NOT_RUN,
    # The feature workflow's own.
    "agent failed": _R.RUN_FAILED,
    "awaiting input": _R.NEEDS_HUMAN_INPUT,
    "low_confidence": _R.NEEDS_HUMAN_INPUT,
    "checks_failed": _R.RETRY_LIMIT,
    "changes_requested": _R.REVISION_LIMIT,
    "repair_limit": _R.REPAIR_LIMIT,
    "admission_refused": _R.NOT_READY,
    "activity_failed": _R.RUN_FAILED,
    "dsl_invalid": _R.RUN_FAILED,
    # What holds a governed run before its first agent run (#793).
    "no_checks_declared": _R.NO_TESTS_COMMAND,
    "policy_invalid": _R.NOT_READY,
    "repository_not_connected": _R.NOT_READY,
    "repository_unavailable": _R.NOT_READY,
    "repo_target_set": _R.NOT_READY,
    "skill_profile_set": _R.NOT_READY,
    "knowledge_synced": _R.NOT_READY,
    # A line station's outcomes.
    "attestation_missing": _R.COULD_NOT_VERIFY,
    "awaiting_input": _R.NEEDS_HUMAN_INPUT,
    "budget_exhausted": _R.SPEND_CAP,
    "claim_conflict": _R.MERGE_CONFLICT,
    "conflict": _R.MERGE_CONFLICT,
    "expired": _R.APPROVAL_EXPIRED,
    "failed": _R.RUN_FAILED,
    "no_checks": _R.NO_TESTS_COMMAND,
    "not_configured": _R.NOT_READY,
    "not_red": _R.UNPROVEN,
    "rejected": _R.REVISION_LIMIT,
    "timed_out": _R.RUN_LIMIT,
    "visit_limit": _R.RUN_LIMIT,
    # A supervised run's.
    "acceptance_unsatisfied": _R.UNPROVEN,
    "merge_conflict": _R.MERGE_CONFLICT,
    "multi_agent_disabled": _R.NOT_READY,
    "rejected_by_human": _R.NEEDS_HUMAN_INPUT,
    "review_rejected": _R.UNPROVEN,
    "role_not_allowed": _R.POLICY_DENIED,
    "subagent_awaiting_input": _R.NEEDS_HUMAN_INPUT,
    "subagent_failed": _R.RUN_FAILED,
    "subagents_not_permitted": _R.POLICY_DENIED,
    # A launched run's.
    "wall_clock_limit_exceeded": _R.RUN_LIMIT,
    # A spent or unreadable hard budget cap (#626).
    "spend_cap_reached": _R.SPEND_CAP,
    "spend_cap_unavailable": _R.SPEND_CAP,
    # ``RunStopReason``.
    "budget": _R.SPEND_CAP,
    "confidence_gate": _R.NEEDS_HUMAN_INPUT,
    "error": _R.RUN_FAILED,
    "iteration_cap": _R.RUN_LIMIT,
    "missing_tool": _R.NOT_READY,
    "model_choice": _R.NEEDS_HUMAN_INPUT,
    "model_refused": _R.NEEDS_HUMAN_INPUT,
    "policy_denied": _R.POLICY_DENIED,
    "provider_failure": _R.RUN_FAILED,
    "time_limit": _R.RUN_LIMIT,
    "tool_failed": _R.RUN_FAILED,
    "unproven": _R.UNPROVEN,
}


def reason_for(*codes: object, default: ExceptionReason = _R.NEEDS_HUMAN_INPUT) -> ExceptionReason:
    """The reason of the first of ``codes`` that is known, reading each up to its ``:``."""
    for code in codes:
        if found := REASON_BY_CODE.get(str(code or "").split(":", 1)[0].strip()):
            return found
    return default


def agent_run_reason(output: Mapping[str, Any] | None) -> ExceptionReason:
    """Why a failed or escalated agent run, outside any workflow run, needs a person."""
    output = output or {}
    supervised = (output.get("artifacts") or {}).get("needs_human_reason")
    return reason_for(
        output.get("error"), supervised, output.get("stop_reason"), default=_R.RUN_FAILED
    )


def held_reason(context: Mapping[str, Any]) -> ExceptionReason:
    """Why a workflow run cannot start an agent yet (#793)."""
    unmet = context.get(PRECONDITIONS_UNMET_KEY) or []
    return reason_for(context.get(POLICY_HELD_KEY), *unmet, default=_R.NOT_READY)


def run_reasons(context: Mapping[str, Any], *, status: str) -> list[ExceptionReason]:
    """Each time a workflow run stopped for a person, oldest first.

    Read from the run's context; ``status`` is the run's, which says whether its last
    step stopped it: a line names its own terminal states.
    """
    # The V1 engine keeps only its last event.
    steps = context.get("transitions") or [{"event": context.get("last_event")}]
    return list(_reasons(steps, context, status))


def _reasons(
    steps: list[Mapping[str, Any]], context: Mapping[str, Any], status: str
) -> Iterator[ExceptionReason]:
    for step in steps:
        event, payload = step.get("event"), step.get("payload") or {}
        stopped = step is steps[-1] and status in ("failed", "escalated")
        if payload.get("parked"):
            yield reason_for(payload["parked"])
        elif not stopped and step.get("to_state") not in ("needs_human_input", "failed"):
            continue
        elif event == "checks_failed" and _security_finding(context):
            yield _R.SECURITY_FINDING
        elif event in ("checks_failed", "changes_requested"):
            # Its payload is the retry's or the review's, not a reason.
            yield reason_for(event)
        else:
            # ``stop`` is the agent run's ``RunStopReason``, beside a bare "agent failed".
            yield reason_for(
                payload.get("stop"),
                payload.get("reason"),
                event,
                default=_R.RUN_FAILED if status == "failed" else _R.NEEDS_HUMAN_INPUT,
            )


def _security_finding(context: Mapping[str, Any]) -> bool:
    """Whether the run's last check attempt failed one of the security gates."""
    attempts = context.get(CHECKS_KEY)
    attempts = attempts if isinstance(attempts, list) else []
    number = attempts[-1].get("attempt") if attempts else None
    last = [a for a in attempts if a.get("attempt") == number]  # one per repository (#381)
    return any(
        check.get("id") in SECURITY_CHECKS and not check.get("passed")
        for attempt in last
        for check in attempt.get("checks") or []
    )
