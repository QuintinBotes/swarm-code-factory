"""Request and response bodies of the board-route routes (#373)."""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from scf_contracts.pm import RouteDecision, RouteMatch, RouteSpec, RouteTarget, check_targets


class RouteCreate(RouteSpec):
    """A route of exactly one board: a tracker connection or a native project."""

    pm_connection_id: uuid.UUID | None = None
    project_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _one_board(self) -> RouteCreate:
        if (self.pm_connection_id is None) == (self.project_id is None):
            raise ValueError("name exactly one board: pm_connection_id or project_id")
        return self


class RoutePatch(BaseModel):
    """Change a route's priority (to reorder it), its match or its targets."""

    model_config = RouteSpec.model_config

    priority: int | None = Field(default=None, ge=0, le=1_000_000)
    match: RouteMatch | None = None
    targets: list[RouteTarget] | None = Field(default=None, min_length=1)

    @field_validator("targets")
    @classmethod
    def _targets(cls, value: list[RouteTarget] | None) -> list[RouteTarget] | None:
        return None if value is None else check_targets(value)


class RouteTargetOut(BaseModel):
    repository_connection_id: uuid.UUID
    #: ``host/owner/name`` of the repository connection.
    repository: str | None
    role: str
    base_branch: str | None


class RouteOut(BaseModel):
    id: uuid.UUID
    pm_connection_id: uuid.UUID | None
    project_id: uuid.UUID | None
    priority: int
    match: RouteMatch
    targets: list[RouteTargetOut]


class BoardMap(BaseModel):
    """A board and its routes in the order they are tried."""

    kind: Literal["tracker", "project"]
    board_id: uuid.UUID
    name: str
    #: The tracker provider, or ``scf`` for a native project.
    provider: str
    #: The tracker's project key, or the native project's key.
    external_project: str
    routes: list[RouteOut]


class ResolveRequest(BaseModel):
    tracker_ref: str = Field(min_length=3, max_length=512, description="provider:key")


class ResolveOut(BaseModel):
    pm_connection_id: uuid.UUID
    decision: RouteDecision
    #: The matched route, when the decision is ``routed``.
    route: RouteOut | None


__all__ = [
    "BoardMap",
    "ResolveOut",
    "ResolveRequest",
    "RouteCreate",
    "RouteOut",
    "RoutePatch",
    "RouteTargetOut",
]
