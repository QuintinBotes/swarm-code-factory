"""The protected gates accept a policy's approval, for low-risk work only (#608)."""

from __future__ import annotations

from typing import Any

import pytest

from scf_contracts import RiskClass, WorkflowDefinition, validate_line
from scf_contracts.autonomy import POLICY_SIGNAL, AutonomyPolicy
from scf_contracts.lines import LineErrorCode, parse_line
from scf_workflow.editor.catalog import Vocabulary, _bundled_definitions
from scf_workflow.editor.diff import definition_diff
from scf_workflow.editor.graph import (
    TransitionEdge,
    WorkflowGraph,
    graph_to_definition,
    graph_to_yaml,
    yaml_to_graph,
)
from scf_workflow.editor.validation import (
    FEATURE_INVARIANTS,
    IssueCode,
    Severity,
    collect_validation_issues,
)
from scf_workflow.exceptions import GuardFailedError, InvalidTransitionError
from scf_workflow.fsm import TransitionGraph
from scf_workflow.temporal.determinism import PureGuardContext, TransitionEvaluator

POLICY = AutonomyPolicy(id="low-risk")
GREEN = {"ci_status_green": True, "spec_validated": True}
#: The protected edges: where each starts and ends, its person's signal, its other signals.
GATES = [
    pytest.param("spec_review", "spec_approved", "spec_approved_by_human", [], id="spec"),
    pytest.param(
        "awaiting_review",
        "merged",
        "review_approved_by_human",
        ["ci_status_green", "spec_validated"],
        id="pr",
    ),
]


def _when(signal: str, others: list[str]) -> str | list[str]:
    return [signal, *others] if others else signal


def _errors(graph: WorkflowGraph, vocabulary: Vocabulary) -> set[str]:
    issues = collect_validation_issues(
        graph,
        vocabulary=vocabulary,
        base_bundled_name="default_feature",
        invariants=FEATURE_INVARIANTS,
    )
    return {i.code for i in issues if i.severity is Severity.ERROR}


@pytest.fixture
def with_policy_edges(bundled_default_graph: WorkflowGraph) -> WorkflowGraph:
    """The bundled workflow with a policy edge beside each protected one."""
    graph = bundled_default_graph.model_copy(deep=True, update={"autonomy_policy": POLICY})
    for n, gate in enumerate(GATES):
        src, dst, _, others = gate.values
        graph.edges.append(
            TransitionEdge(
                id=f"p{n}", from_state=src, to_state=dst, when=_when(POLICY_SIGNAL, others)
            )
        )
    return graph


def _swap(graph: WorkflowGraph, src: str, dst: str, when: str | list[str]) -> WorkflowGraph:
    out = graph.model_copy(deep=True)
    [edge] = [e for e in out.edges if (e.from_state, e.to_state) == (src, dst)]
    edge.when = when
    return out


def test_policy_edges_beside_the_persons_are_publishable(
    with_policy_edges: WorkflowGraph, vocabulary: Vocabulary
) -> None:
    assert _errors(with_policy_edges, vocabulary) == set()


def test_without_a_declared_policy_they_are_refused_as_before(
    with_policy_edges: WorkflowGraph, vocabulary: Vocabulary
) -> None:
    graph = with_policy_edges.model_copy(update={"autonomy_policy": None})
    assert {IssueCode.PROTECTED_INVARIANT_VIOLATION, IssueCode.UNKNOWN_EVENT} <= _errors(
        graph, vocabulary
    )


def test_policy_approves_no_other_step(
    bundled_default_graph: WorkflowGraph, vocabulary: Vocabulary
) -> None:
    graph = bundled_default_graph.model_copy(deep=True, update={"autonomy_policy": POLICY})
    _swap_target = next(e for e in graph.edges if e.from_state == "verifying" and e.when)
    _swap_target.when = POLICY_SIGNAL
    assert IssueCode.UNKNOWN_EVENT in _errors(graph, vocabulary)


# --------------------------------------------------------------------------- #
# The editor and the line validator hold the same rule                         #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("src", "dst", "person", "others"), GATES)
@pytest.mark.parametrize("policy", [None, POLICY], ids=["undeclared", "declared"])
@pytest.mark.parametrize("signal", ["person", POLICY_SIGNAL, "ci_status_green"])
def test_both_copies_of_the_rule_agree(
    bundled_default_graph: WorkflowGraph,
    vocabulary: Vocabulary,
    src: str,
    dst: str,
    person: str,
    others: list[str],
    policy: AutonomyPolicy | None,
    signal: str,
) -> None:
    when = person if signal == "person" else signal
    graph = _swap(bundled_default_graph, src, dst, when)
    graph.autonomy_policy = policy
    document: dict[str, Any] = {
        "workflow": "mini",
        "dsl_version": "2",
        "initial": src,
        "terminals": {dst: "succeeded"},
        "stations": {src: {"kind": "human", "gate": "pr", "sla_seconds": 3600}},
        "transitions": [{"from": src, "to": dst, "when": when}],
    }
    if policy is not None:
        document["autonomy_policy"] = policy.model_dump()

    editor_refuses = IssueCode.PROTECTED_INVARIANT_VIOLATION in _errors(graph, vocabulary)
    line_refuses = LineErrorCode.PROTECTED_INVARIANT_VIOLATION in {
        e.code for e in validate_line(parse_line(document))
    }

    allowed = when == person or (when == POLICY_SIGNAL and policy is not None)
    assert (editor_refuses, line_refuses) == (not allowed, not allowed)


# --------------------------------------------------------------------------- #
# Who may take the policy edge                                                 #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(("src", "dst", "person", "others"), GATES)
@pytest.mark.parametrize("risk_class", [RiskClass.HIGH, RiskClass.CRITICAL, None])
def test_high_and_critical_work_never_takes_the_policy_edge(
    with_policy_edges: WorkflowGraph,
    src: str,
    dst: str,
    person: str,
    others: list[str],
    risk_class: RiskClass | None,
) -> None:
    evaluator = TransitionEvaluator(graph_to_definition(with_policy_edges))
    ctx = PureGuardContext(merge_signals={**GREEN, POLICY_SIGNAL: True}, risk_class=risk_class)

    with pytest.raises(GuardFailedError):
        evaluator.resolve(src, POLICY_SIGNAL, pure_guard_ctx=ctx)
    # Nor by the back door: another signal of the edge, with the policy's already set.
    for other in others:
        with pytest.raises(GuardFailedError):
            evaluator.resolve(src, other, pure_guard_ctx=ctx)
    # A person still passes it.
    assert evaluator.resolve(src, person, pure_guard_ctx=ctx).to_state == dst


@pytest.mark.parametrize(("src", "dst", "person", "others"), GATES)
@pytest.mark.parametrize("risk_class", [RiskClass.MINIMAL, RiskClass.LOW])
def test_low_work_takes_it_where_a_policy_is_declared(
    with_policy_edges: WorkflowGraph,
    src: str,
    dst: str,
    person: str,
    others: list[str],
    risk_class: RiskClass,
) -> None:
    ctx = PureGuardContext(merge_signals=dict(GREEN), risk_class=risk_class)
    declared = graph_to_definition(with_policy_edges)
    undeclared = declared.model_copy(update={"autonomy_policy": None})

    decision = TransitionEvaluator(declared).resolve(src, POLICY_SIGNAL, pure_guard_ctx=ctx)
    assert decision.to_state == dst
    with pytest.raises(GuardFailedError):
        TransitionEvaluator(undeclared).resolve(src, POLICY_SIGNAL, pure_guard_ctx=ctx)


@pytest.mark.parametrize(("src", "dst", "person", "others"), GATES)
def test_the_in_process_engine_knows_no_risk_class_so_never_takes_it(
    with_policy_edges: WorkflowGraph, src: str, dst: str, person: str, others: list[str]
) -> None:
    fsm = TransitionGraph.from_definition(graph_to_definition(with_policy_edges))
    said = {**GREEN, POLICY_SIGNAL: True, "risk_class": "low"}  # a caller's word changes nothing

    for event in (POLICY_SIGNAL, *others):
        with pytest.raises(InvalidTransitionError):
            fsm.find(src, event, context=said)
    assert fsm.find(src, person, context=said).to_state == dst


# --------------------------------------------------------------------------- #
# The definition keeps it, and no shipped one has it                           #
# --------------------------------------------------------------------------- #


def test_the_policy_survives_the_editor(with_policy_edges: WorkflowGraph) -> None:
    text = graph_to_yaml(with_policy_edges)
    assert yaml_to_graph(text).autonomy_policy == POLICY
    assert graph_to_definition(yaml_to_graph(text)).autonomy_policy == POLICY


def test_turning_it_on_shows_in_the_diff(with_policy_edges: WorkflowGraph) -> None:
    off = with_policy_edges.model_copy(update={"autonomy_policy": None})
    diff = definition_diff(off, with_policy_edges, from_revision=1, to_revision=2)
    assert diff.policy_changed


@pytest.mark.parametrize("definition", _bundled_definitions(), ids=lambda d: d.name)
def test_no_shipped_definition_turns_it_on(definition: WorkflowDefinition) -> None:
    assert definition.autonomy_policy is None
    for t in definition.transitions:
        assert POLICY_SIGNAL not in {
            t.action,
            *([t.when] if isinstance(t.when, str) else t.when or []),
        }
