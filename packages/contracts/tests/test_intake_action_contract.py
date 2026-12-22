"""Contract of the policy-gated internal action (#628)."""

from scf_contracts.automation import ActionImpact, AutomationActionType, action_impact


def test_dispatch_run_is_internal_and_reversible() -> None:
    action = AutomationActionType("dispatch_run")
    assert action_impact(action) == ActionImpact(reversible=True, external=False)
    assert not action_impact(action).needs_person
