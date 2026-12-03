"""``GET /integrations/pm/connections/{id}/queue`` (#386 criterion 6)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth import rbac
from scf_contracts import UserRole
from scf_db.models import Project
from scf_db.models.enums import PMConnectionStatus, PMProvider
from scf_db.models.pm import PMConnection, PMDispatchQueueEntry

from .conftest import OTHER_WORKSPACE_ID, WORKSPACE_ID

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def _connection(factory: sessionmaker[Session], workspace_id: uuid.UUID) -> uuid.UUID:
    with factory() as session:
        project_id = session.scalar(select(Project.id).where(Project.workspace_id == workspace_id))
        connection = PMConnection(
            workspace_id=workspace_id,
            provider=PMProvider.GITHUB_ISSUES,
            name="GitHub Issues",
            project_id=project_id,
            external_project_key=f"acme/widgets-{workspace_id.hex[:4]}",
            external_project_id="10",
            status=PMConnectionStatus.CONNECTED,
        )
        session.add(connection)
        session.commit()
        return connection.id


def _entry(
    factory: sessionmaker[Session],
    connection_id: uuid.UUID,
    workspace_id: uuid.UUID,
    external_id: str,
    *,
    priority: int | None,
    minutes: int,
    reason: str = "max_active_runs_reached",
    dropped: bool = False,
) -> None:
    with factory() as session:
        session.add(
            PMDispatchQueueEntry(
                workspace_id=workspace_id,
                connection_id=connection_id,
                external_id=external_id,
                priority=priority,
                labelled_at=T0 + timedelta(minutes=minutes),
                delivery_id=f"gh-{workspace_id.hex[:4]}-{external_id}",
                payload={},
                reason=reason,
                dropped_at=T0 if dropped else None,
            )
        )
        session.commit()


def test_the_queue_lists_waiting_entries_in_pick_order_with_why(
    client_factory, session_factory: sessionmaker[Session]
) -> None:
    connection_id = _connection(session_factory, WORKSPACE_ID)
    _entry(session_factory, connection_id, WORKSPACE_ID, "10", priority=None, minutes=0)
    _entry(session_factory, connection_id, WORKSPACE_ID, "11", priority=2, minutes=1)
    _entry(
        session_factory,
        connection_id,
        WORKSPACE_ID,
        "12",
        priority=1,
        minutes=3,
        reason="dependency #9 open",
    )
    _entry(session_factory, connection_id, WORKSPACE_ID, "13", priority=1, minutes=2)
    _entry(
        session_factory,
        connection_id,
        WORKSPACE_ID,
        "14",
        priority=0,
        minutes=0,
        reason="issue_closed",
        dropped=True,
    )

    response = client_factory(role=UserRole.VIEWER).get(
        f"/integrations/pm/connections/{connection_id}/queue"
    )

    assert response.status_code == 200
    assert [(e["external_id"], e["priority"], e["reason"]) for e in response.json()] == [
        ("13", 1, "max_active_runs_reached"),
        ("12", 1, "dependency #9 open"),
        ("11", 2, "max_active_runs_reached"),
        ("10", None, "max_active_runs_reached"),
    ]
    assert response.json()[0]["delivery_id"] == f"gh-{WORKSPACE_ID.hex[:4]}-13"


def test_the_queue_requires_read(
    client_factory, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    connection_id = _connection(session_factory, WORKSPACE_ID)
    monkeypatch.setitem(rbac.ROLE_PERMISSIONS, UserRole.VIEWER, frozenset())

    response = client_factory(role=UserRole.VIEWER).get(
        f"/integrations/pm/connections/{connection_id}/queue"
    )

    assert response.status_code == 403


def test_the_queue_never_shows_another_workspaces_entries(
    client_factory, session_factory: sessionmaker[Session]
) -> None:
    theirs = _connection(session_factory, OTHER_WORKSPACE_ID)
    _entry(session_factory, theirs, OTHER_WORKSPACE_ID, "7", priority=1, minutes=0)

    response = client_factory(role=UserRole.ADMIN).get(
        f"/integrations/pm/connections/{theirs}/queue"
    )

    assert response.status_code == 404
