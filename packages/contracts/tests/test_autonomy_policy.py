"""When policy may pass a gate in a person's place (ADR-0021, #608)."""

from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from scf_contracts import RiskClass, WorkflowDefinition
from scf_contracts.automation import HUMAN_GATE_EVENTS
from scf_contracts.autonomy import (
    POLICY_SIGNAL,
    AutonomyPolicy,
    PolicyDecider,
    policy_decider,
    policy_may_approve,
)

POLICY = AutonomyPolicy(id="low-risk")


@pytest.mark.parametrize("state", ["spec_review", "plan_review", "awaiting_review"])
@pytest.mark.parametrize(
    ("risk_class", "open_"),
    [
        (RiskClass.MINIMAL, True),
        (RiskClass.LOW, True),
        (RiskClass.HIGH, False),
        (RiskClass.CRITICAL, False),
        (None, False),  # not known is not low
    ],
)
def test_only_minimal_and_low_work_is_open_to_policy(
    state: str, risk_class: RiskClass | None, open_: bool
) -> None:
    assert policy_may_approve(state, POLICY, risk_class) is open_
    assert policy_may_approve(state, None, risk_class) is False


@pytest.mark.parametrize("state", ["needs_human_input", "awaiting_approval", "merged"])
def test_no_other_gate_is_open_to_policy(state: str) -> None:
    assert policy_may_approve(state, POLICY, RiskClass.MINIMAL) is False


def test_no_caller_may_send_the_policy_s_approval() -> None:
    """Automations and ``/workflow/runs/{id}/transition`` refuse these events."""
    assert POLICY_SIGNAL in HUMAN_GATE_EVENTS


def test_the_decider_names_the_policy_and_the_version_that_decided() -> None:
    decider = policy_decider(POLICY, {"max_files": 5, "paths": ["docs/**"]})

    TypeAdapter(PolicyDecider).validate_python(decider)
    name, _, digest = decider.partition("@")
    assert name == "policy:low-risk"
    assert digest.startswith("sha256:") and len(digest) == len("sha256:") + 64
    assert decider == policy_decider(POLICY, {"paths": ["docs/**"], "max_files": 5})
    assert decider != policy_decider(POLICY, {"paths": ["docs/**"], "max_files": 6})


@pytest.mark.parametrize(
    "decider",
    ["policy:low-risk", "low-risk@sha256:" + "a" * 64, "policy:x@sha256:abc", "person:7f3a"],
)
def test_anything_else_is_no_policy_decider(decider: str) -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(PolicyDecider).validate_python(decider)


@pytest.mark.parametrize(
    "declared", [{}, {"id": ""}, {"id": "Low Risk"}, {"id": "a@b"}, {"id": "x", "tiers": ["high"]}]
)
def test_a_malformed_autonomy_policy_is_refused(declared: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        WorkflowDefinition.model_validate({"name": "x", "autonomy_policy": declared})


def test_a_definition_without_one_declares_none() -> None:
    assert WorkflowDefinition(name="x").autonomy_policy is None
