"""Board routes stored in ``board_route`` (#373): which repositories a board's items go to.

A board is a tracker connection or a native project of the caller's workspace. Every
target must be an active repository connection of that workspace. The matching
itself is :func:`scf_integrations.routing.resolve`; this module only stores routes and
reads them back in the form it takes, and turns its decision into a run's repository
(:func:`routed_target`) for dispatch, ``POST /agent/runs`` and native task runs (#374).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_contracts import RepoTarget
from scf_contracts.pm import BoardRoute as RouteContract
from scf_contracts.pm import RouteMatch, RouteTarget, RoutingFacts
from scf_db.models.connections import RepositoryConnection
from scf_db.models.pm import PMConnection
from scf_db.models.project import Project
from scf_db.models.routing import BoardRoute, BoardRouteTarget
from scf_integrations.routing import resolve

#: The reason a route with several targets is refused while a run takes one repository.
MULTI_REPOSITORY_ROUTE = "multi_repository_route"


class RouteNotFound(LookupError):
    """No such route or board in the caller's workspace (404)."""


class RouteRefused(ValueError):
    """The route cannot be stored as asked (422)."""


class NotRouted(ValueError):
    """The board's routes give the item no single repository; the message says why."""


def find_board(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    pm_connection_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
) -> PMConnection | Project:
    """The workspace's tracker connection or project; another workspace's is none."""
    row: PMConnection | Project | None = (
        session.get(PMConnection, pm_connection_id)
        if pm_connection_id is not None
        else session.get(Project, project_id)
    )
    if row is None or row.workspace_id != workspace_id:
        raise RouteNotFound("board")
    return row


def _check_targets(session: Session, workspace_id: uuid.UUID, targets: list[RouteTarget]) -> None:
    for target in targets:
        repo = session.get(RepositoryConnection, target.repository_connection_id)
        if repo is None or repo.workspace_id != workspace_id or not repo.is_active:
            raise RouteRefused(
                f"repository connection {target.repository_connection_id} is not an active "
                "repository of this workspace"
            )


def _set_targets(route: BoardRoute, targets: list[RouteTarget]) -> None:
    route.targets = [
        BoardRouteTarget(
            repository_connection_id=t.repository_connection_id,
            role=t.role.value,
            base_branch=t.base_branch,
            position=i,
        )
        for i, t in enumerate(targets)
    ]


def create_route(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    pm_connection_id: uuid.UUID | None,
    project_id: uuid.UUID | None,
    priority: int,
    match: RouteMatch,
    targets: list[RouteTarget],
) -> BoardRoute:
    find_board(session, workspace_id, pm_connection_id=pm_connection_id, project_id=project_id)
    _check_targets(session, workspace_id, targets)
    route = BoardRoute(
        workspace_id=workspace_id,
        pm_connection_id=pm_connection_id,
        project_id=project_id,
        priority=priority,
        match=match.model_dump(mode="json", exclude_defaults=True),
    )
    _set_targets(route, targets)
    session.add(route)
    session.commit()
    return route


def find_route(session: Session, workspace_id: uuid.UUID, route_id: uuid.UUID) -> BoardRoute:
    row = session.get(BoardRoute, route_id)
    if row is None or row.workspace_id != workspace_id:
        raise RouteNotFound("route")
    return row


def update_route(
    session: Session,
    workspace_id: uuid.UUID,
    route_id: uuid.UUID,
    *,
    priority: int | None = None,
    match: RouteMatch | None = None,
    targets: list[RouteTarget] | None = None,
) -> BoardRoute:
    route = find_route(session, workspace_id, route_id)
    if targets is not None:
        _check_targets(session, workspace_id, targets)
        _set_targets(route, targets)
    if priority is not None:
        route.priority = priority
    if match is not None:
        route.match = match.model_dump(mode="json", exclude_defaults=True)
    session.commit()
    return route


def delete_route(session: Session, workspace_id: uuid.UUID, route_id: uuid.UUID) -> None:
    session.delete(find_route(session, workspace_id, route_id))
    session.commit()


def to_contract(route: BoardRoute) -> RouteContract:
    return RouteContract(
        id=route.id,
        priority=route.priority,
        match=RouteMatch.model_validate(route.match),
        targets=[
            RouteTarget(
                repository_connection_id=t.repository_connection_id,
                role=t.role,  # type: ignore[arg-type]  # validated to RouteRole
                base_branch=t.base_branch,
            )
            for t in route.targets
        ],
    )


def routes_of(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    pm_connection_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
) -> list[BoardRoute]:
    """A board's routes in the order the resolver tries them."""
    board = (
        BoardRoute.pm_connection_id == pm_connection_id
        if pm_connection_id is not None
        else BoardRoute.project_id == project_id
    )
    return list(
        session.scalars(
            select(BoardRoute)
            .where(BoardRoute.workspace_id == workspace_id, board)
            .order_by(BoardRoute.priority, BoardRoute.created_at)
        )
    )


def board_routes(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    pm_connection_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
) -> list[RouteContract]:
    """A board's routes as :func:`scf_integrations.routing.resolve` takes them."""
    rows = routes_of(
        session, workspace_id, pm_connection_id=pm_connection_id, project_id=project_id
    )
    return [to_contract(r) for r in rows]


def repository_paths(
    session: Session, workspace_id: uuid.UUID, ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, str]:
    """``host/owner/name`` of each of the workspace's repository connections in ``ids``."""
    if not ids:
        return {}
    rows = session.scalars(
        select(RepositoryConnection).where(
            RepositoryConnection.workspace_id == workspace_id,
            RepositoryConnection.id.in_(set(ids)),
        )
    )
    return {r.id: f"{r.host}/{r.name}" for r in rows}


def routed_target(
    session: Session,
    workspace_id: uuid.UUID,
    facts: RoutingFacts,
    *,
    pm_connection_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
) -> RepoTarget:
    """The repository the board's routes send an item with ``facts`` to, or ``NotRouted``.

    Unroutable and ambiguous items carry the resolver's reason. A route with several
    targets is refused (:data:`MULTI_REPOSITORY_ROUTE`) until runs take several
    repositories. The caller still checks the repository is connected: a route can
    outlive a deactivated repository.
    """
    routes = board_routes(
        session, workspace_id, pm_connection_id=pm_connection_id, project_id=project_id
    )
    decision = resolve(routes, facts)
    if decision.outcome != "routed":
        raise NotRouted(f"{decision.outcome}: {decision.reason}")
    if len(decision.targets) > 1:
        raise NotRouted(
            f"{MULTI_REPOSITORY_ROUTE}: route {decision.route_id} names "
            f"{len(decision.targets)} repositories and a run takes one"
        )
    target = decision.targets[0]
    repo = session.get(RepositoryConnection, target.repository_connection_id)
    assert repo is not None  # a foreign key; targets are checked against the workspace
    return RepoTarget(repo=repo.name, base_branch=target.base_branch or repo.default_branch)


def board_repositories(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    pm_connection_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
) -> set[str]:
    """The lower-cased path of every repository any of the board's routes targets."""
    ids = [
        t.repository_connection_id
        for r in routes_of(
            session, workspace_id, pm_connection_id=pm_connection_id, project_id=project_id
        )
        for t in r.targets
    ]
    if not ids:
        return set()
    rows = session.scalars(
        select(RepositoryConnection.name).where(RepositoryConnection.id.in_(set(ids)))
    )
    return {name.lower() for name in rows}


__all__ = [
    "MULTI_REPOSITORY_ROUTE",
    "NotRouted",
    "RouteNotFound",
    "RouteRefused",
    "board_repositories",
    "board_routes",
    "create_route",
    "delete_route",
    "find_board",
    "find_route",
    "repository_paths",
    "routed_target",
    "routes_of",
    "to_contract",
    "update_route",
]
