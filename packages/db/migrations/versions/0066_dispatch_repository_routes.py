"""Move each tracker connection's dispatch repository into a default board route (#374)

``pm_connection.config["dispatch"]["repository"]`` named the one repository issue
dispatch acted on; board routes (0065) replace it. For every connection whose
dispatch config names a repository, ``upgrade``:

* creates a default route (an empty match at priority 1000) targeting that
  repository when an active repository connection of the same workspace names it,
  by path or host id, as dispatch's ``repo_connected`` check did;
* otherwise records the repository at ``config["unrouted_dispatch_repository"]``
  and logs the connection, since it could not have dispatched;
* and removes ``repository`` from the dispatch config either way.

``downgrade`` puts ``repository`` back from the default route this revision
created (or from the recorded value) and removes those routes.

Revision ID: 0066_dispatch_repository_routes
Revises: 0065_board_routes
Create Date: 2026-12-02
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from alembic import op

from scf_db.base import json_type

# revision identifiers, used by Alembic.
revision: str = "0066_dispatch_repository_routes"
down_revision: str | None = "0065_board_routes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

#: The default route's priority: after any route a person adds below it.
DEFAULT_PRIORITY = 1000
#: Where a dispatch repository that no active connection names is recorded.
UNROUTED = "unrouted_dispatch_repository"

_connection = sa.table(
    "pm_connection",
    sa.column("id", sa.Uuid()),
    sa.column("workspace_id", sa.Uuid()),
    sa.column("config", json_type()),
)
_repo = sa.table(
    "repository_connection",
    sa.column("id", sa.Uuid()),
    sa.column("workspace_id", sa.Uuid()),
    sa.column("repo_id", sa.String()),
    sa.column("name", sa.String()),
    sa.column("is_active", sa.Boolean()),
    sa.column("created_at", sa.DateTime(timezone=True)),
)
_route = sa.table(
    "board_route",
    sa.column("id", sa.Uuid()),
    sa.column("workspace_id", sa.Uuid()),
    sa.column("pm_connection_id", sa.Uuid()),
    sa.column("priority", sa.Integer()),
    sa.column("match", json_type()),
    sa.column("created_at", sa.DateTime(timezone=True)),
    sa.column("updated_at", sa.DateTime(timezone=True)),
)
_target = sa.table(
    "board_route_target",
    sa.column("id", sa.Uuid()),
    sa.column("route_id", sa.Uuid()),
    sa.column("repository_connection_id", sa.Uuid()),
    sa.column("role", sa.String()),
    sa.column("base_branch", sa.String()),
    sa.column("position", sa.Integer()),
    sa.column("created_at", sa.DateTime(timezone=True)),
    sa.column("updated_at", sa.DateTime(timezone=True)),
)


def _connections(bind: sa.Connection) -> list[tuple[uuid.UUID, uuid.UUID, dict[str, Any]]]:
    rows = bind.execute(
        sa.select(_connection.c.id, _connection.c.workspace_id, _connection.c.config)
    )
    return [(r.id, r.workspace_id, dict(r.config or {})) for r in rows]


def upgrade() -> None:
    bind = op.get_bind()
    now = datetime.now(UTC)
    for connection_id, workspace_id, config in _connections(bind):
        dispatch = config.get("dispatch")
        if not isinstance(dispatch, dict) or "repository" not in dispatch:
            continue
        dispatch = dict(dispatch)
        repository = dispatch.pop("repository")
        config = {**config, "dispatch": dispatch}
        repo_id = None
        if isinstance(repository, str) and repository:
            repo_id = bind.scalar(
                sa.select(_repo.c.id)
                .where(
                    _repo.c.workspace_id == workspace_id,
                    _repo.c.is_active.is_(True),
                    (_repo.c.repo_id == repository)
                    | (sa.func.lower(_repo.c.name) == repository.lower()),
                )
                .order_by(_repo.c.created_at)
                .limit(1)
            )
        if repo_id is not None:
            route_id = uuid.uuid4()
            bind.execute(
                sa.insert(_route).values(
                    id=route_id,
                    workspace_id=workspace_id,
                    pm_connection_id=connection_id,
                    priority=DEFAULT_PRIORITY,
                    match={},
                    created_at=now,
                    updated_at=now,
                )
            )
            bind.execute(
                sa.insert(_target).values(
                    id=uuid.uuid4(),
                    route_id=route_id,
                    repository_connection_id=repo_id,
                    role="primary",
                    base_branch=None,
                    position=0,
                    created_at=now,
                    updated_at=now,
                )
            )
        elif repository:
            config[UNROUTED] = repository
            logger.warning(
                "pm_connection %s: dispatch repository %r is not connected in its workspace; "
                "no default route created (recorded at config.%s)",
                connection_id,
                repository,
                UNROUTED,
            )
        bind.execute(
            sa.update(_connection).where(_connection.c.id == connection_id).values(config=config)
        )


def downgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.select(_route.c.id, _route.c.pm_connection_id, _route.c.match, _repo.c.name)
        .join(_target, _target.c.route_id == _route.c.id)
        .join(_repo, _repo.c.id == _target.c.repository_connection_id)
        .where(_route.c.priority == DEFAULT_PRIORITY, _route.c.pm_connection_id.is_not(None))
    ).all()
    defaults = [row for row in rows if not row.match]
    restored = {row.pm_connection_id: row.name for row in defaults}
    for connection_id, _workspace_id, config in _connections(bind):
        unrouted = config.pop(UNROUTED, None)
        repository = restored.get(connection_id) or unrouted
        dispatch = config.get("dispatch")
        if repository is None or not isinstance(dispatch, dict):
            continue
        config["dispatch"] = {**dispatch, "repository": repository}
        bind.execute(
            sa.update(_connection).where(_connection.c.id == connection_id).values(config=config)
        )
    route_ids = [row.id for row in defaults]
    if route_ids:
        bind.execute(sa.delete(_target).where(_target.c.route_id.in_(route_ids)))
        bind.execute(sa.delete(_route).where(_route.c.id.in_(route_ids)))
