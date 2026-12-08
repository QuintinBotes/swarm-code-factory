"""Bodies of the feature flag routes (#225).

Every body forbids fields it does not name: a flag carries a state and a rollout
rule, never a value payload, so it cannot become a configuration store.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChangeRef(_Strict):
    """The delivered change a flag shipped with: its repository and landed commit."""

    repository: str = Field(min_length=3, max_length=255, pattern=r"^[\w.-]+/[\w.-]+$")
    commit: str = Field(pattern=r"^[0-9a-f]{7,64}$")


class FlagCreate(_Strict):
    key: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,127}$")
    enabled: bool = False
    rollout_percent: int = Field(default=100, ge=0, le=100)
    change: ChangeRef | None = None


class FlagUpdate(_Strict):
    """Only the fields given change; ``change: null`` unbinds the flag."""

    enabled: bool | None = None
    rollout_percent: int | None = Field(default=None, ge=0, le=100)
    change: ChangeRef | None = None


class FlagOut(BaseModel):
    id: uuid.UUID
    key: str
    enabled: bool
    rollout_percent: int
    change: ChangeRef | None
    state_changed_at: datetime
    archived_at: datetime | None
    created_at: datetime


__all__ = ["ChangeRef", "FlagCreate", "FlagOut", "FlagUpdate"]
