"""When policy may pass a human gate in a person's place (ADR-0021, #608).

A workflow definition opts in by declaring ``autonomy_policy``. Its edges may then
carry :data:`POLICY_SIGNAL` where a gate needs a person's, and such an edge is open to
``minimal`` and ``low`` work only. No shipped definition declares one.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Collection, Mapping
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, StringConstraints

from scf_contracts.audit import canonical_json
from scf_contracts.risk import RiskClass

#: The event of a policy approval, in place of a ``*_by_human`` one.
POLICY_SIGNAL = "approved_by_policy"
#: The only work policy may approve; widening this needs a new ADR.
POLICY_RISK_CLASSES = frozenset({RiskClass.MINIMAL, RiskClass.LOW})
#: The states of the ``spec``, ``plan`` and ``pr`` gates: the only ones it covers.
POLICY_GATE_STATES = frozenset({"spec_review", "plan_review", "awaiting_review"})

_POLICY_ID = r"[a-z0-9][a-z0-9._-]{0,63}"
#: Who decided, where a person's identity would stand: the policy, at one version.
PolicyDecider = Annotated[
    str, StringConstraints(pattern=rf"^policy:{_POLICY_ID}@sha256:[0-9a-f]{{64}}$")
]


class AutonomyPolicy(BaseModel):
    """A definition's ``autonomy_policy``: which policy may approve its gates."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: Annotated[str, StringConstraints(pattern=rf"^{_POLICY_ID}$")]


AUTO_APPROVER = AutonomyPolicy(id="auto-approver")


class PolicyApproval(BaseModel):
    """The durable result of a policy-approved feature gate."""

    approval_id: uuid.UUID
    decider: PolicyDecider
    risk_class: RiskClass


def carries_gate_signal(
    signals: Collection[str], required: str, policy: AutonomyPolicy | None
) -> bool:
    """Whether a protected edge carries what its invariant requires.

    The person's signal always does; the policy's only where a policy is declared.
    """
    return required in signals or (policy is not None and POLICY_SIGNAL in signals)


def policy_may_approve(
    from_state: str, policy: AutonomyPolicy | None, risk_class: RiskClass | None
) -> bool:
    """Whether the policy edge out of ``from_state`` is open. An unknown class is not low."""
    return (
        policy is not None
        and from_state in POLICY_GATE_STATES
        and risk_class in POLICY_RISK_CLASSES
    )


def policy_decider(policy: AutonomyPolicy, document: Mapping[str, Any]) -> str:
    """``policy:<id>@<digest>``: the digest is of ``document``, all the policy decides by."""
    digest = hashlib.sha256(canonical_json(dict(document)).encode("utf-8")).hexdigest()
    return f"policy:{policy.id}@sha256:{digest}"


__all__ = [
    "AUTO_APPROVER",
    "POLICY_GATE_STATES",
    "POLICY_RISK_CLASSES",
    "POLICY_SIGNAL",
    "AutonomyPolicy",
    "PolicyApproval",
    "PolicyDecider",
    "carries_gate_signal",
    "policy_decider",
    "policy_may_approve",
]
