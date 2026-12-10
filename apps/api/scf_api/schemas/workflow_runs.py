"""Schemas for the list of governed workflow runs (#616)."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel

__all__ = ["WorkflowRunPage", "WorkflowRunSummary"]


class WorkflowRunSummary(BaseModel):
    """One governed run, as ``GET /workflow/runs`` lists it."""

    id: uuid.UUID
    task_id: uuid.UUID
    title: str
    #: The repository the run's task changes first; ``None`` when the task names none.
    repository: str | None
    state: str
    status: str
    #: Where the run is: ``spec``, ``plan``, ``build``, ``verify``, ``review`` or ``done``
    #: for a feature run, the line's own station for a line run. A run that paused or
    #: ended early keeps the station it stopped at; ``None`` when that was not recorded.
    station: str | None
    #: When it last came to that station; ``None`` when that was not recorded.
    station_since: datetime | None
    #: A person must act before it goes on: a gate, a pull request to review, or a run
    #: that stopped to ask.
    waiting_on_person: bool
    started_at: datetime
    updated_at: datetime
    #: Builder agent runs started for it.
    attempts: int
    #: Its priced ledger cost so far; ``None`` when the ledger holds no priced call.
    cost_usd: float | None
    #: Calls the ledger holds no price for, which ``cost_usd`` leaves out.
    unpriced_calls: int


class WorkflowRunPage(BaseModel):
    items: list[WorkflowRunSummary]
    #: Pass as ``cursor`` for the next page; ``None`` on the last one.
    next_cursor: str | None = None
