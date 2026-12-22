"""Request/response schemas for the ``/context`` router (spec J §2.1)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from scf_api.schemas.knowledge import KnowledgeHistoryStart
from scf_contracts.dtos import Moment

#: Bundle section names, in priority order (spec J §2.1).
SectionName = Literal["facts", "knowledge", "specs", "memories", "instructions"]

#: Item kinds a bundle can carry.
ItemKind = Literal["fact", "chunk", "spec", "memory", "instruction"]

#: Kinds recorded in ``agent_run.context_refs`` (spec J §2.5).
RefKind = Literal["fact", "chunk", "spec", "memory"]

#: Budget templates (spec J §2.1).
TemplateName = Literal["default", "review", "implementation", "research"]


class AssembleIn(BaseModel):
    """Body for ``POST /context/assemble`` (also the MCP tool's input)."""

    task: str = Field(min_length=1, max_length=20_000)
    budget_tokens: int = Field(default=8_000, ge=500, le=200_000)
    template: TemplateName = "default"
    agent_run_id: uuid.UUID | None = None
    entities: list[Annotated[str, Field(max_length=200)]] | None = Field(
        default=None, max_length=50
    )
    spec_ids: list[Annotated[str, Field(max_length=200)]] | None = Field(
        default=None, max_length=50
    )
    #: Repositories (``owner/name``) whose instruction files the bundle may
    #: carry. Left out, a run's ``repo_targets`` decide (#524).
    repos: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = Field(
        default=None, max_length=20
    )
    at: Moment | None = Field(
        default=None,
        description="A past moment: the facts and passages as SCF had them then (default now)",
    )


class ContextItemOut(BaseModel):
    """One included bundle item; ``source`` labels its origin (ADR-0014)."""

    kind: ItemKind
    id: str
    source: str
    text: str
    tokens: int
    section: SectionName
    conflict: bool = False


class DroppedItemOut(BaseModel):
    """A candidate the bundle left out, with the reason."""

    kind: ItemKind
    id: str
    source: str
    reason: str
    tokens: int


class ContextRefOut(BaseModel):
    """One ``context_refs`` entry, as stored on the agent run (spec J §2.5)."""

    kind: RefKind
    id: str


class AssembleOut(BaseModel):
    """The token-budgeted bundle (spec J §2.1)."""

    template: TemplateName
    budget_tokens: int
    total_tokens: int
    #: Retrieval honesty envelope (ADR-0018), straight from the knowledge
    #: service: with no embedder these are ``["bm25"]`` / ``"unconfigured"``.
    legs: list[str]
    vector_leg: str
    rerank: str
    items: list[ContextItemOut]
    #: The first few left-out items of each kind; ``dropped_total`` counts every one.
    dropped: list[DroppedItemOut]
    dropped_total: int = 0
    context_refs: list[ContextRefOut]
    agent_run_id: uuid.UUID | None = None
    #: The moment that was asked for, null for now; and the sources whose history begins
    #: only after it, of which the bundle holds no passage (#781).
    at: datetime | None = None
    history_starts: list[KnowledgeHistoryStart] = Field(default_factory=list)


__all__ = [
    "AssembleIn",
    "AssembleOut",
    "ContextItemOut",
    "ContextRefOut",
    "DroppedItemOut",
    "ItemKind",
    "RefKind",
    "SectionName",
    "TemplateName",
]
