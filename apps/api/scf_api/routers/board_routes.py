"""Board routes (#373): which repositories each board's items may change.

* ``POST /integration/routes``                — add a route to a board (admin).
* ``PATCH|DELETE /integration/routes/{route_id}`` — change, reorder (by ``priority``)
  or delete a route (admin).
* ``GET /integration/routes/map``             — every board, its routes and their
  repositories (any member).
* ``POST /integration/routes/resolve``        — where a tracker item would go: it
  re-fetches the item and runs the resolver, and starts and writes nothing.

Every change is audited.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import defaultdict
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_api.auth.rbac import Permission
from scf_api.auth.service import AuthServiceDep
from scf_api.db import get_db
from scf_api.deps import Principal
from scf_api.routers._rbac import require_permission
from scf_api.routers.agent import TrackerAdapterFactoryDep
from scf_api.schemas.board_routes import (
    BoardMap,
    ResolveOut,
    ResolveRequest,
    RouteCreate,
    RouteOut,
    RoutePatch,
    RouteTargetOut,
)
from scf_api.services.agent_dispatch import TrackerRefNotFound, resolve_tracker_ref
from scf_api.services.board_routes import (
    RouteNotFound,
    RouteRefused,
    create_route,
    delete_route,
    repository_paths,
    routes_of,
    to_contract,
    update_route,
)
from scf_contracts.pm import RouteMatch
from scf_db.models.pm import PMConnection
from scf_db.models.project import Project
from scf_db.models.routing import BoardRoute
from scf_integrations.pm.errors import ExternalNotFound
from scf_integrations.routing import resolve

router = APIRouter(prefix="/integration/routes", tags=["integration"])

SessionDep = Annotated[Session, Depends(get_db)]
AdminDep = Annotated[Principal, Depends(require_permission(Permission.ADMIN))]
ReaderDep = Annotated[Principal, Depends(require_permission(Permission.READ))]


def _out(route: BoardRoute, paths: dict[uuid.UUID, str]) -> RouteOut:
    return RouteOut(
        id=route.id,
        pm_connection_id=route.pm_connection_id,
        project_id=route.project_id,
        priority=route.priority,
        match=RouteMatch.model_validate(route.match),
        targets=[
            RouteTargetOut(
                repository_connection_id=t.repository_connection_id,
                repository=paths.get(t.repository_connection_id),
                role=t.role,
                base_branch=t.base_branch,
            )
            for t in route.targets
        ],
    )


def _one_out(session: Session, workspace_id: uuid.UUID, route: BoardRoute) -> RouteOut:
    ids = [t.repository_connection_id for t in route.targets]
    return _out(route, repository_paths(session, workspace_id, ids))


def _audit(
    service: AuthServiceDep, principal: Principal, action: str, route_id: uuid.UUID, details: dict
) -> None:
    service.audit.emit(
        action=action,
        principal=principal,
        target_type="board_route",
        target_id=route_id,
        details=details,
    )


@router.post("", response_model=RouteOut, status_code=status.HTTP_201_CREATED)
def add_route(
    body: RouteCreate, principal: AdminDep, session: SessionDep, service: AuthServiceDep
) -> RouteOut:
    try:
        route = create_route(
            session,
            principal.workspace_id,
            pm_connection_id=body.pm_connection_id,
            project_id=body.project_id,
            priority=body.priority,
            match=body.match,
            targets=body.targets,
        )
    except RouteNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{exc} not found") from None
    except RouteRefused as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    _audit(service, principal, "board_route.created", route.id, body.model_dump(mode="json"))
    return _one_out(session, principal.workspace_id, route)


@router.patch("/{route_id}", response_model=RouteOut)
def change_route(
    route_id: uuid.UUID,
    patch: RoutePatch,
    principal: AdminDep,
    session: SessionDep,
    service: AuthServiceDep,
) -> RouteOut:
    try:
        route = update_route(
            session,
            principal.workspace_id,
            route_id,
            priority=patch.priority,
            match=patch.match,
            targets=patch.targets,
        )
    except RouteNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "route not found") from None
    except RouteRefused as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
    details = patch.model_dump(mode="json", exclude_unset=True)
    _audit(service, principal, "board_route.updated", route.id, details)
    return _one_out(session, principal.workspace_id, route)


@router.delete("/{route_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_route(
    route_id: uuid.UUID, principal: AdminDep, session: SessionDep, service: AuthServiceDep
) -> Response:
    try:
        delete_route(session, principal.workspace_id, route_id)
    except RouteNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "route not found") from None
    _audit(service, principal, "board_route.deleted", route_id, {})
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/map", response_model=list[BoardMap])
def route_map(principal: ReaderDep, session: SessionDep) -> list[BoardMap]:
    """Every board of the workspace with its routes in the order they are tried."""
    ws = principal.workspace_id
    routes = list(
        session.scalars(
            select(BoardRoute)
            .where(BoardRoute.workspace_id == ws)
            .order_by(BoardRoute.priority, BoardRoute.created_at)
        )
    )
    paths = repository_paths(
        session, ws, [t.repository_connection_id for r in routes for t in r.targets]
    )
    by_board: dict[uuid.UUID, list[RouteOut]] = defaultdict(list)
    for route in routes:
        board_id = route.pm_connection_id or route.project_id
        assert board_id is not None  # ck_board_route_one_board
        by_board[board_id].append(_out(route, paths))
    connections = session.scalars(
        select(PMConnection).where(PMConnection.workspace_id == ws).order_by(PMConnection.name)
    )
    projects = session.scalars(
        select(Project).where(Project.workspace_id == ws).order_by(Project.key)
    )
    return [
        BoardMap(
            kind="tracker",
            board_id=c.id,
            name=c.name,
            provider=c.provider.value,
            external_project=c.external_project_key,
            routes=by_board[c.id],
        )
        for c in connections
    ] + [
        BoardMap(
            kind="project",
            board_id=p.id,
            name=p.name,
            provider="scf",
            external_project=p.key,
            routes=by_board[p.id],
        )
        for p in projects
    ]


@router.post("/resolve", response_model=ResolveOut)
def resolve_route(
    body: ResolveRequest,
    principal: ReaderDep,
    session: SessionDep,
    tracker_adapters: TrackerAdapterFactoryDep,
) -> ResolveOut:
    """Re-fetch the tracker item and say which route takes it; starts and stores nothing."""
    try:
        ref = resolve_tracker_ref(session, principal.workspace_id, body.tracker_ref)
        external = asyncio.run(tracker_adapters(ref.connection).fetch_external(ref.external_id))
    except (TrackerRefNotFound, ExternalNotFound):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "tracker ref not found") from None
    rows = {
        r.id: r
        for r in routes_of(session, principal.workspace_id, pm_connection_id=ref.connection.id)
    }
    decision = resolve([to_contract(r) for r in rows.values()], external.routing)
    matched = rows.get(decision.route_id) if decision.route_id else None
    return ResolveOut(
        pm_connection_id=ref.connection.id,
        decision=decision,
        route=_one_out(session, principal.workspace_id, matched) if matched else None,
    )


__all__ = ["router"]
