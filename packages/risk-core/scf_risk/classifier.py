"""Derive a change's risk floor from its diff facts (spec A §3.1, §4.2), or estimate it
before there is a diff, from the paths it may touch (#615).

Pure, total and deterministic: no I/O, no clock, and no input makes it raise.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from scf_contracts import ChangeSignals, DerivedRisk, RiskRule, RiskRules
from scf_risk.rules import globs_meet, matches


def derive(signals: ChangeSignals, rules: RiskRules) -> DerivedRisk:
    """``max(class of every matching rule, default)``, or ``fallback`` when signals are missing.

    The policy default is the floor: a matching rule can raise the class, never
    lower it, so adding a rule never makes a change less risky.
    """
    if not signals.available:
        return DerivedRisk(
            risk_class=rules.fallback,
            fallback_applied=True,
            reason=signals.unavailable_reason or "change signals unavailable",
        )
    return _floor(rules, lambda rule: matches(rule, signals.paths))


def estimate(globs: Sequence[str], rules: RiskRules) -> DerivedRisk:
    """The highest class a change confined to ``globs`` could derive.

    Every rule whose paths could meet one of them counts. With no globs nothing bounds
    the change, so ``fallback`` applies.
    """
    if not globs:
        return derive(
            ChangeSignals(available=False, unavailable_reason="no paths bound the change"), rules
        )
    return _floor(
        rules, lambda rule: any(globs_meet(glob, path) for glob in globs for path in rule.paths)
    )


def _floor(rules: RiskRules, applies: Callable[[RiskRule], bool]) -> DerivedRisk:
    matched = [
        (rule_id, rule.risk_class)
        for rule_id, rule in zip(rules.rule_ids(), rules.derive, strict=True)
        if applies(rule)
    ]
    return DerivedRisk(
        risk_class=max([rules.default, *(risk_class for _, risk_class in matched)]),
        matched_rule_ids=[matched_id for matched_id, _ in matched],
    )


__all__ = ["derive", "estimate"]
