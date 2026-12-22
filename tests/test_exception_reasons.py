"""Every place the factory stops for a person has a typed reason (#625, criterion 1).

The walk reads the source for the codes each pause site writes, so a new one fails here
until ``REASON_BY_CODE`` names its reason.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

from scf_contracts.enums import ApprovalGate, RunStopReason
from scf_contracts.exception_reasons import (
    REASON_BY_CODE,
    SECURITY_CHECKS,
    ExceptionReason,
    agent_run_reason,
    held_reason,
    reason_for,
    run_reasons,
)
from scf_contracts.lines import (
    APPROVED,
    FAILURE_OUTCOMES,
    SERVICE_CATALOG,
    SUCCEEDED,
    UNROUTABLE_OUTCOMES,
)
from scf_policy.dependency_gate import DEPENDENCY_CHECK
from scf_policy.sast_gate import SAST_CHECK
from scf_policy.secret_gate import SECRET_SCAN_CHECK
from scf_workflow.default_workflow import default_feature_definition
from scf_workflow.temporal import station_workflow, workflows

ROOT = Path(__file__).parent.parent
#: Where runs stop for a person.
SOURCES = (
    "apps/worker/scf_worker",
    "packages/workflow-engine/scf_workflow",
    "packages/multi-agent-coordinator/scf_coordinator",
)
#: What gives a pause its code, as the first argument.
CALLS = {"ReviewerRefused", "_not_run", "_escalate"}
#: What carries one, as an argument's name or the attribute or variable it is set on.
FIELDS = {"pause_reason", "needs_human_reason", "pause", "proof_pause"}
#: The functions that return one last.
RETURNS = {"audit_criteria", "_criterion_proof"}
#: Where a site passes on another site's code, which the walk finds where it is written.
PASSED_ON = {
    "agent.needs_human_reason",
    "checks.pause_reason",
    "gate.reason",
    "gates_pause",
    "human_input.reason",
    "pause",
    "proof_pause",
    "redact(pause)",
    "refused.reason",
    "refusal.reason",
    "result.error",
    "result.status.value",
    "result.stop_detail",
    "state.needs_human_reason",
    "state.policy_conflict",
}
#: An agent run's own words: its ``stop_reason`` beside them is what is mapped.
PROSE = {
    "declared checks failed",
    "no acceptance criterion proven",
    "no changes",
    "proof_summary(proofs)",
}


def _name(node: ast.AST) -> str:
    return getattr(node, "id", None) or getattr(node, "attr", None) or ""


def _sites(tree: ast.AST) -> Iterator[ast.expr]:
    """Each expression in ``tree`` that a pause site uses as its reason."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            called = _name(node.func)
            if called in CALLS:
                yield node.args[1 if called == "_escalate" else 0]
            elif called == "GateDecision":
                yield from (k.value for k in node.keywords if k.arg == "reason")
            elif called == "_masked" and isinstance(node.args[0], ast.JoinedStr):
                yield node.args[0]
            elif called == "_advance" and any(
                isinstance(a, ast.Constant) and a.value == "low_confidence" for a in node.args
            ):
                for keyword in node.keywords:
                    if isinstance(keyword.value, ast.Dict):
                        pairs = zip(keyword.value.keys, keyword.value.values, strict=True)
                        yield from (v for k, v in pairs if getattr(k, "value", "") == "reason")
            yield from (k.value for k in node.keywords if k.arg in FIELDS)
        elif isinstance(node, ast.Assign) and any(_name(t) in FIELDS for t in node.targets):
            yield node.value
        elif isinstance(node, ast.FunctionDef) and node.name in RETURNS:
            for returned in (n.value for n in ast.walk(node) if isinstance(n, ast.Return)):
                if isinstance(returned, ast.Tuple):
                    yield returned.elts[-1]


def _codes(node: ast.expr, constants: dict[str, str]) -> Iterator[str]:
    """The codes ``node`` can be, each up to its ``:``; the source text of one not known."""
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            yield from _codes(value, constants)
    elif isinstance(node, ast.IfExp):
        yield from _codes(node.body, constants)
        yield from _codes(node.orelse, constants)
    elif isinstance(node, ast.JoinedStr):
        first = node.values[0]
        start = first.value if isinstance(first, ast.FormattedValue) else first
        yield from _codes(start, constants)
    elif isinstance(node, ast.Constant):
        if node.value is not None:
            yield str(node.value).split(":")[0].strip()
    elif isinstance(node, ast.Call) and _name(node.func) == "_masked":
        yield from _codes(node.args[0], constants)
    elif not isinstance(node, ast.Name) or node.id not in constants:
        yield ast.unparse(node)
    else:
        yield constants[node.id]


def _written() -> dict[str, str]:
    """Each code a pause site writes, and a file it is written in."""
    trees = {
        path: ast.parse(path.read_text())
        for source in SOURCES
        for path in sorted((ROOT / source).rglob("*.py"))
    }
    shared: dict[str, str] = {}
    own: dict[Path, dict[str, str]] = {}
    for path, tree in trees.items():
        own[path] = {
            _name(target): node.value.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            for target in node.targets
        }
        shared |= {name: value for name, value in own[path].items() if name.isupper()}
    return {
        code: str(path.relative_to(ROOT))
        for path, tree in trees.items()
        for site in _sites(tree)
        for code in _codes(site, shared | own[path])
    }


def test_every_pause_site_in_the_source_maps_to_a_typed_reason() -> None:
    written = _written()

    # The walk finds the sites: one of each kind it reads.
    for code in (
        "reviewer_not_configured",
        "red_team_failed",
        "tests_weakened",
        "could_not_verify",
        "verifier_unavailable",
        "no_tests_command",
        "subagent_failed",
        "multi_agent_disabled",
        "agent failed",
    ):
        assert code in written
    unmapped = {
        code: path
        for code, path in written.items()
        if code not in REASON_BY_CODE and code not in PASSED_ON | PROSE
    }
    assert unmapped == {}, "add each to REASON_BY_CODE in scf_contracts/exception_reasons.py"


def test_every_code_a_run_can_stop_with_maps_to_a_typed_reason() -> None:
    """The closed sets: an agent run's stops, a line's outcomes, the workflows' own events."""
    stops = {stop.value for stop in RunStopReason}
    outcomes = FAILURE_OUTCOMES | UNROUTABLE_OUTCOMES | station_workflow.PARK_OUTCOMES
    for entry in SERVICE_CATALOG.values():
        outcomes |= entry.outcomes | entry.failure_outcomes
    edges = {
        edge.when
        for edge in default_feature_definition().transitions
        if edge.to_state == "needs_human_input" and edge.when
    }
    events = {
        value
        for module in (workflows, station_workflow)
        for name, value in vars(module).items()
        if name in ("EVENT_ACTIVITY_FAILED", "EVENT_DSL_INVALID", "EVENT_ADMISSION_REFUSED")
    }
    assert edges == {"low_confidence", "checks_failed", "changes_requested"}
    assert "activity_failed" in events

    codes = stops | (outcomes - {SUCCEEDED, APPROVED}) | edges | events
    assert codes - set(REASON_BY_CODE) == set()


def test_every_hold_before_the_first_agent_run_maps_to_a_typed_reason() -> None:
    from scf_api.services.run_hold import _POLICY_REASONS, _PRECONDITION_REASONS

    assert {*_POLICY_REASONS, *_PRECONDITION_REASONS} - set(REASON_BY_CODE) == set()
    assert held_reason({"preconditions_unmet": ["policy_loaded"]}) == "not_ready"


def test_the_approval_gates_are_all_reasons() -> None:
    from scf_api.services.inbox import _GATE_REASONS

    assert set(_GATE_REASONS) <= set(ApprovalGate)
    assert _GATE_REASONS[ApprovalGate.AUTOMATION_ACTION] is ExceptionReason.HELD_ACTION


def test_the_security_checks_are_the_security_gates() -> None:
    assert {SECRET_SCAN_CHECK, SAST_CHECK, DEPENDENCY_CHECK} == SECURITY_CHECKS


@pytest.mark.parametrize("reason", list(ExceptionReason))
def test_only_the_urgent_reasons_page(reason: ExceptionReason) -> None:
    urgent = {
        "kill_switch",
        "fuse_tripped",
        "canary_restore_failed",
        "security_finding",
        "benchmark_regression",
        "task_failed",
    }
    assert reason.pages is (reason.value in urgent)


def _step(to_state: str, event: str, **payload: object) -> dict[str, object]:
    return {"to_state": to_state, "event": event, "payload": payload}


def test_each_stop_of_a_run_is_read_oldest_first() -> None:
    context = {
        "transitions": [
            _step("executing", "start"),
            _step("verifying", "run_checks"),
            _step("needs_human_input", "low_confidence", reason="tests_weakened: tests/a.py"),
            _step("executing", "resume"),
            _step("needs_human_input", "low_confidence", reason="agent failed", stop="budget"),
        ]
    }
    assert run_reasons(context, status="escalated") == ["tests_weakened", "spend_cap"]


def test_a_retry_that_used_up_its_checks_says_whether_a_security_gate_failed() -> None:
    context = {"transitions": [_step("needs_human_input", "checks_failed", retry_count=3)]}
    assert run_reasons(context, status="escalated") == [ExceptionReason.RETRY_LIMIT]

    failed = [
        {"attempt": 1, "checks": [{"id": "sast", "passed": False}]},
        {"attempt": 2, "checks": [{"id": "unit", "passed": False}, {"id": "sast", "passed": True}]},
    ]
    assert run_reasons({**context, "checks": failed}, status="escalated") == ["retry_limit"]
    failed[-1]["checks"] = [{"id": "secret_scan", "passed": False}]
    assert run_reasons({**context, "checks": failed}, status="escalated") == ["security_finding"]


def test_a_line_s_own_states_are_read_from_the_run_s_status() -> None:
    parked = _step("build", "awaiting_input", visit=1, parked="awaiting_input")
    stopped = _step("gave_up", "timed_out", visit=1)
    done = _step("shipped", "succeeded", visit=1)

    both = {"transitions": [parked, stopped]}
    assert run_reasons(both, status="failed") == ["needs_human_input", "run_limit"]
    assert run_reasons({"transitions": [parked, done]}, status="succeeded") == ["needs_human_input"]
    assert run_reasons({}, status="running") == []
    assert run_reasons({"start_error": "refused"}, status="failed") == ["run_failed"]


def test_an_agent_run_outside_a_workflow_names_its_own_reason() -> None:
    coded = {"error": "no_tests_command: none declared", "stop_reason": "unproven"}
    assert agent_run_reason(coded) is ExceptionReason.NO_TESTS_COMMAND
    supervised = {"artifacts": {"needs_human_reason": "merge_conflict"}}
    assert agent_run_reason(supervised) is ExceptionReason.MERGE_CONFLICT
    assert agent_run_reason({"error": "boom", "stop_reason": "time_limit"}) == "run_limit"
    assert agent_run_reason(None) is ExceptionReason.RUN_FAILED
    assert reason_for(None, "never heard of it") is ExceptionReason.NEEDS_HUMAN_INPUT


@pytest.mark.parametrize("refusal", ["spend_cap_reached: budget 'a'", "spend_cap_unavailable: x"])
def test_a_hard_cap_refusal_is_a_spend_cap(refusal: str) -> None:
    assert reason_for(refusal) is ExceptionReason.SPEND_CAP
