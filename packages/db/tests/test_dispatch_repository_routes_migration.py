"""Migration 0062: a connection's dispatch repository becomes its default route (#374)."""

from __future__ import annotations

import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from scf_db.models import Project, RepositoryConnection, Workspace
from scf_db.models.enums import PMProvider
from scf_db.models.pm import PMConnection
from scf_db.models.routing import BoardRoute

DB_ROOT = Path(__file__).resolve().parent.parent
WS, OTHER = uuid.uuid4(), uuid.uuid4()
PROJECTS = {key: uuid.uuid4() for key in ("acme/api", "acme/gone", "acme/web", "acme/none")}


def _connection(key: str, dispatch: dict) -> PMConnection:
    return PMConnection(
        id=uuid.uuid4(),
        workspace_id=WS,
        project_id=PROJECTS[key],  # one GitHub Issues board per project until #371
        provider=PMProvider.GITHUB_ISSUES,
        name=key,
        external_project_key=key,
        external_project_id=key,
        config={"dispatch": dispatch, "keep": 1},
    )


def test_migration_0062_routes_connected_repositories_and_records_the_rest(
    tmp_path: Path,
) -> None:
    cfg = Config(str(DB_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_ROOT / "migrations"))
    url = f"sqlite:///{tmp_path / 'scf_test.db'}"
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0061_board_routes")

    engine = create_engine(url)
    api = RepositoryConnection(id=uuid.uuid4(), workspace_id=WS, repo_id="9", name="acme/api")
    routed = _connection("acme/api", {"enabled": True, "repository": "Acme/API"})
    unconnected = _connection("acme/gone", {"enabled": True, "repository": "acme/gone"})
    foreign = _connection("acme/web", {"enabled": True, "repository": "acme/web"})
    untouched = _connection("acme/none", {"enabled": False})
    with Session(engine, expire_on_commit=False) as s:
        s.add_all([Workspace(id=WS, name="a", slug="a"), Workspace(id=OTHER, name="b", slug="b")])
        s.flush()
        s.add_all(
            Project(id=p, workspace_id=WS, name=k, key=k.upper()) for k, p in PROJECTS.items()
        )
        s.flush()
        s.add_all(
            [
                api,
                # The same path in another workspace, and an inactive one, route nothing.
                RepositoryConnection(workspace_id=OTHER, repo_id="7", name="acme/web"),
                RepositoryConnection(
                    workspace_id=WS, repo_id="8", name="acme/gone", is_active=False
                ),
                routed,
                unconnected,
                foreign,
                untouched,
            ]
        )
        s.commit()

    command.upgrade(cfg, "0062_dispatch_repository_routes")
    with Session(engine) as s:
        routes = list(s.scalars(select(BoardRoute)))
        assert [(r.pm_connection_id, r.priority, r.match) for r in routes] == [
            (routed.id, 1000, {})
        ]
        assert [(t.repository_connection_id, t.role) for t in routes[0].targets] == [
            (api.id, "primary")
        ]
        configs = {c.id: c.config for c in s.scalars(select(PMConnection))}
    assert configs[routed.id] == {"dispatch": {"enabled": True}, "keep": 1}
    assert configs[unconnected.id] == {
        "dispatch": {"enabled": True},
        "keep": 1,
        "unrouted_dispatch_repository": "acme/gone",
    }
    assert configs[foreign.id]["unrouted_dispatch_repository"] == "acme/web"
    assert configs[untouched.id] == {"dispatch": {"enabled": False}, "keep": 1}

    command.downgrade(cfg, "0061_board_routes")
    with Session(engine) as s:
        assert list(s.scalars(select(BoardRoute))) == []
        configs = {c.id: c.config for c in s.scalars(select(PMConnection))}
    assert configs[routed.id] == {
        "dispatch": {"enabled": True, "repository": "acme/api"},
        "keep": 1,
    }
    assert configs[unconnected.id] == {
        "dispatch": {"enabled": True, "repository": "acme/gone"},
        "keep": 1,
    }
    assert configs[untouched.id] == {"dispatch": {"enabled": False}, "keep": 1}
    engine.dispose()
