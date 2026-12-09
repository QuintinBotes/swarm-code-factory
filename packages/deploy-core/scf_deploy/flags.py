"""Feature flag evaluation: pure, deterministic, off unless a live flag says on (#225).

A subject's bucket is the SHA-256 of ``"<flag key>:<subject key>"``, so the same
flag state and subject give the same answer in every process (Python's ``hash`` is
seeded per process), and different flags bucket the same subject independently.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

#: Buckets per percentage point: a rule is exact to 0.01 of a point.
_BUCKETS = 10_000


@dataclass(frozen=True)
class FlagState:
    """What evaluation reads of a flag."""

    key: str
    enabled: bool
    rollout_percent: int
    archived: bool = False


def evaluate_flag(flag: FlagState | None, subject: str) -> bool:
    """Whether ``subject`` gets the flag; an unknown, archived or disabled flag is off."""
    if flag is None or flag.archived or not flag.enabled:
        return False
    digest = hashlib.sha256(f"{flag.key}:{subject}".encode()).digest()
    bucket = int.from_bytes(digest[:8], "big") % _BUCKETS
    return bucket < flag.rollout_percent * (_BUCKETS // 100)


__all__ = ["FlagState", "evaluate_flag"]
