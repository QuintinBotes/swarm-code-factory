"""The policy's ``risk_rules`` block and what one rule means.

The models (and their load-time validation) live in ``scf_contracts`` because
``Policy`` carries them. This module adds the two things a rule does at
classification time: match paths, or globs when there are no paths yet.
``RiskRules.rule_ids()`` names the rules.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from scf_contracts import RiskClassRequirements, RiskRule, RiskRules
from scf_contracts.conditions import matches_glob


def matches(rule: RiskRule, paths: Iterable[str]) -> bool:
    """True if any path matches any of the rule's globs.

    Uses the ``matches_glob`` policy-condition op, so a risk rule and a
    conditional policy rule cannot disagree about what a glob means.
    """
    return any(matches_glob(path, rule.paths) for path in paths)


def globs_meet(left: str, right: str) -> bool:
    """Whether some path could match both globs. May say yes when none does, never no
    when one does.
    """
    return any(_meet(a, b) for a in _whole_path(left) for b in _whole_path(right))


def _whole_path(glob: str) -> list[str]:
    """The globs on a whole path that ``glob`` stands for: one with no ``/`` also matches
    a file's name in any directory.
    """
    glob = re.sub(r"\[!?\]?[^\]]*\]", "?", glob)  # a character class, as any character
    return [glob] if "/" in glob else [glob, f"*/{glob}"]


def _meet(a: str, b: str) -> bool:
    # row[j]: whether a[i:] and b[j:] can match the same text; built from the ends.
    row = [False] * (len(b) + 1)
    for i in range(len(a), -1, -1):
        below, row = row, [False] * (len(b) + 1)
        for j in range(len(b), -1, -1):
            if i == len(a) and j == len(b):
                row[j] = True
            elif i < len(a) and a[i] == "*":
                row[j] = below[j] or (j < len(b) and row[j + 1])
            elif j < len(b) and b[j] == "*":
                row[j] = row[j + 1] or (i < len(a) and below[j])
            elif i < len(a) and j < len(b):
                row[j] = below[j + 1] and (a[i] == b[j] or "?" in (a[i], b[j]))
    return row[0]


__all__ = ["RiskClassRequirements", "RiskRule", "RiskRules", "globs_meet", "matches"]
