"""Schemas for the audit of sampled delivered changes (#403)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "AuditSettings",
    "AuditVerdictIn",
    "ChangeAuditOut",
    "GateAccuracy",
    "GateReport",
]


class AuditSettings(BaseModel):
    """The share of delivered changes selected for audit, from a hash of the run id."""

    audit_sample_rate: float = Field(ge=0, le=1)


class AuditVerdictIn(BaseModel):
    """A person's judgement of one selected change: one verdict per criterion."""

    model_config = ConfigDict(extra="forbid")

    verdicts: dict[str, Literal["met", "not_met", "cannot_tell"]]
    would_accept: bool
    note: str | None = Field(default=None, max_length=10_000)


class ChangeAuditOut(BaseModel):
    """A selected change and, once audited, its verdict. Never who audited it."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workflow_run_id: uuid.UUID
    reason: str
    criteria: list[str]
    gates: dict[str, dict[str, bool]]
    verdicts: dict[str, str]
    would_accept: bool | None
    note: str | None
    audited_at: datetime | None
    created_at: datetime


class GateAccuracy(BaseModel):
    """How often one gate was wrong on the audited changes it judged."""

    audited: int
    false_accepts: int
    false_rejects: int
    #: #228's ``failed`` outcomes among gate-passed changes; ``unmeasured`` until #228.
    failed_outcomes: int | Literal["unmeasured"]


class GateReport(BaseModel):
    """Per gate, over the changes selected in ``[since, until)``."""

    since: datetime
    until: datetime
    gates: dict[str, GateAccuracy]
