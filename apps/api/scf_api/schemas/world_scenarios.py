"""What a scenario takes and gives: ``/world/scenarios`` (#783)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from scf_api.schemas.world import ChangesOut, NeighbourOut, StatementIn
from scf_world.scenarios import MAX_CHANGES, Change
from scf_world.time import ensure_utc

MAX_NAME = 200

#: One out of range is refused here, not when it is used.
Moment = Annotated[datetime, AfterValidator(ensure_utc)]


def _storable(item: Any) -> None:
    """Refuse text that Postgres can't store, wherever it is in ``item``."""
    if isinstance(item, str):
        if any(char == "\x00" or "\ud800" <= char <= "\udfff" for char in item):
            raise ValueError("text can't hold a NUL character or half a surrogate pair")
    elif isinstance(item, Mapping):
        for pair in item.items():
            _storable(pair)
    elif isinstance(item, list | tuple):
        for part in item:
            _storable(part)


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    @model_validator(mode="before")
    @classmethod
    def _check_text(cls, data: Any) -> Any:
        _storable(data)
        return data


class ScenarioIn(_Body):
    name: str = Field(min_length=1, max_length=MAX_NAME)
    #: World time: what follows is shown from this moment on. Left out, it is now.
    at: Moment | None = None
    #: Record time: it starts from what SCF knew then. Left out, it is now.
    as_of: Moment | None = None


class ScenarioEditIn(_Body):
    """What is left out stays as it is."""

    name: str | None = Field(default=None, min_length=1, max_length=MAX_NAME)
    at: Moment | None = None
    as_of: Moment | None = None


class ScenarioChangeIn(BaseModel):
    """``add`` takes a statement, ``withdraw`` a fact, and ``change`` both."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["add", "change", "withdraw"]
    fact_id: uuid.UUID | None = None
    statement: StatementIn | None = None

    def to_change(self) -> Change:
        said = self.statement.to_input() if self.statement is not None else None
        return Change(self.action, self.fact_id, said)


class ScenarioChangesIn(_Body):
    changes: list[ScenarioChangeIn] = Field(max_length=MAX_CHANGES)


class ScenarioChangeOut(BaseModel):
    #: ``add``, ``change`` or ``withdraw``.
    action: str
    fact_id: uuid.UUID | None
    #: The fact it changes or withdraws, in words.
    fact: str | None
    #: What it says instead, in words, and as ``PUT …/changes`` takes it; null once that was
    #: removed for good.
    text: str | None
    statement: StatementIn | None


class ScenarioOut(BaseModel):
    id: uuid.UUID
    name: str
    at: datetime
    as_of: datetime
    started_at: datetime
    #: The name or email of whoever started it.
    owner_name: str | None
    #: Whether the caller may change it or throw it away: its owner or an admin.
    can_edit: bool


class ScenarioListOut(BaseModel):
    items: list[ScenarioOut]


class ScenarioDetailOut(ScenarioOut):
    changes: list[ScenarioChangeOut]


class ScenarioFactOut(BaseModel):
    """A fact that would be there, or would go. It has no id: it is no fact."""

    text: str
    subject: NeighbourOut
    valid_from: datetime | None
    valid_from_precision: str
    valid_to: datetime | None
    valid_to_precision: str
    #: What works it out, such as ``transitive`` or ``rule:<key>``; null when it is stated.
    rule: str | None
    because: list[str]


class ScenarioConflictOut(BaseModel):
    kind: str
    detail: str
    facts: list[str]


class ScenarioSpecOut(BaseModel):
    """An approved spec that rests on a fact the scenario changes or takes away."""

    spec_key: str
    name: str
    version: int


class ScenarioResultOut(BaseModel):
    """What differs from the facts at the scenario's moment, worked out now."""

    #: The limit it goes over; then all else is empty.
    refused: str | None
    #: What could not be worked out; the rest is here.
    problems: list[str]
    added: list[ScenarioFactOut]
    gone: list[ScenarioFactOut]
    conflicts: list[ScenarioConflictOut]
    specs: list[ScenarioSpecOut]
    #: What really changed since it started, of the things it is about, the newest first.
    #: ``next_cursor`` is set when there is more than is shown.
    changed: ChangesOut


class ScenarioSuggestedOut(BaseModel):
    proposal_ids: list[uuid.UUID]
