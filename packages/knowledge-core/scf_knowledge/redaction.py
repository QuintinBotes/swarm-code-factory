"""Defensive secret redaction for persisted retrieval content (F20).

F09's gateway redacts MCP resource content on egress, but F20 persists that
content *at rest* in ``retrieval_chunk`` — so a redaction miss would be durable.
:func:`redact_secrets` is the defence-in-depth pass run again immediately before
persistence (idempotent); repository sync runs it over each file's whole text
before chunking.

The patterns live in :mod:`scf_contracts.redaction`, shared with the Temporal
payload codec so a fix there reaches both (#604).
"""

from __future__ import annotations

from scf_contracts.redaction import REDACTED, redact_secrets

__all__ = ["REDACTED", "redact_secrets"]
