"""Schemas for the inbox (#389, #617, #625)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from scf_contracts.exception_reasons import ExceptionReason

__all__ = ["InboxCount", "InboxItem", "InboxItemStateIn", "InboxKind", "InboxPage"]

InboxKind = Literal[
    "approval",
    "run_parked",
    "run_failed",
    "run_needs_input",
    "changes_requested",
    "factory_paused",
    "factory_resumed",
    "deploy_gate",
    "spec_question",
    "spec_fact_changed",
    "spec_facts_unrecorded",
    "incident",
    "budget_over_cap",
    "page",
    "autonomy_proposal",
    "autonomy_lowered",
    "world_review",
    "world_alert",
]


class InboxItem(BaseModel):
    """One thing waiting on a person."""

    #: Derived from the source (``approval:<id>``, ``run:<id>:<n>``, ``review:<id>``).
    id: str
    kind: InboxKind
    #: Why it needs a person: what the inbox groups by.
    exception: ExceptionReason
    title: str
    reason: str
    #: ``blocking`` when work waits on it.
    urgency: Literal["blocking", "normal"]
    waiting_since: datetime
    #: Where to act, as a path in the web app.
    link: str
    #: The caller's mark: ``open`` until they mark it ``done`` or ``dismissed``.
    state: Literal["open", "done", "dismissed"] = "open"


class InboxPage(BaseModel):
    items: list[InboxItem]
    #: Pass as ``cursor`` for the next page; ``None`` on the last one.
    next_cursor: str | None = None


class InboxCount(BaseModel):
    count: int


class InboxItemStateIn(BaseModel):
    #: ``open`` takes the mark back: the item is in the caller's inbox again (#726).
    state: Literal["open", "done", "dismissed"]
