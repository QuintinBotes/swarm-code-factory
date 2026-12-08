"""``GET /integrations/pm/dispatch`` and ``POST .../dispatch/resume`` (#393 criterion 4)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.observability.audit import AuditLog
from scf_api.services.pm_service import PMConnectionService
from scf_contracts import UserRole
from scf_db.models.pm import PMDispatchPause

from .conftest import OTHER_WORKSPACE_ID, WORKSPACE_ID

RUN_ID = uuid.UUID("00000000-0000-0000-0000-00000000d393")


@pytest.fixture
def resumed() -> list[uuid.UUID]:
    """Workspaces handed to the worker's resume task (recorded, no broker)."""
    return []


@pytest.fixture
def pm_service(
    session_factory: sessionmaker[Session],
    vault,
    audit: AuditLog,
    resumed: list[uuid.UUID],
) -> PMConnectionService:
    return PMConnectionService(
        session_factory=session_factory,
        vault=vault,
        audit=audit,
        resume_dispatch_enqueue=resumed.append,
    )


def _pause(factory: sessionmaker[Session], workspace_id: uuid.UUID = WORKSPACE_ID) -> None:
    with factory() as session:
        session.add(
            PMDispatchPause(
                workspace_id=workspace_id,
                reason="model_credit_exhausted",
                paused_by="model_provider",
                paused_at=datetime(2026, 12, 2, 9, 0, tzinfo=UTC),
                run_id=RUN_ID,
            )
        )
        session.commit()


def test_get_dispatch_returns_the_pause_state(
    client_factory: Callable[..., TestClient], session_factory: sessionmaker[Session]
) -> None:
    viewer = client_factory(role=UserRole.VIEWER)
    assert viewer.get("/integrations/pm/dispatch").json()["paused"] is False

    _pause(session_factory)

    state = viewer.get("/integrations/pm/dispatch").json()
    assert state["paused"] is True
    assert state["reason"] == "model_credit_exhausted"
    assert state["paused_by"] == "model_provider"
    assert state["run_id"] == str(RUN_ID)
    assert state["paused_at"].startswith("2026-12-02T09:00")
    # Another workspace's pause is its own.
    other = client_factory(role=UserRole.VIEWER, workspace_id=OTHER_WORKSPACE_ID)
    assert other.get("/integrations/pm/dispatch").json()["paused"] is False


def test_resume_clears_the_pause_is_audited_and_starts_the_queue(
    client_factory: Callable[..., TestClient],
    session_factory: sessionmaker[Session],
    audit: AuditLog,
    resumed: list[uuid.UUID],
) -> None:
    _pause(session_factory)

    response = client_factory(role=UserRole.ADMIN).post("/integrations/pm/dispatch/resume")

    assert response.status_code == 200
    assert response.json()["paused"] is False
    with session_factory() as session:
        assert session.scalars(select(PMDispatchPause)).all() == []
    assert resumed == [WORKSPACE_ID]
    [entry] = [e for e in audit.store.all() if e.action == "pm_dispatch_resumed"]
    assert entry.workspace_id == WORKSPACE_ID
    assert entry.actor == "user:00000000-0000-0000-0000-0000000000b2"
    assert entry.metadata["paused_by_run"] == str(RUN_ID)


@pytest.mark.parametrize("role", [UserRole.MEMBER, UserRole.VIEWER, UserRole.AGENT_RUNNER])
def test_resume_requires_a_workspace_admin(
    client_factory: Callable[..., TestClient],
    session_factory: sessionmaker[Session],
    resumed: list[uuid.UUID],
    role: UserRole,
) -> None:
    _pause(session_factory)

    response = client_factory(role=role).post("/integrations/pm/dispatch/resume")

    assert response.status_code == 403
    with session_factory() as session:
        assert len(session.scalars(select(PMDispatchPause)).all()) == 1
    assert resumed == []


def test_resume_when_not_paused_starts_nothing(
    client_factory: Callable[..., TestClient], resumed: list[uuid.UUID]
) -> None:
    response = client_factory(role=UserRole.ADMIN).post("/integrations/pm/dispatch/resume")
    assert response.status_code == 200
    assert response.json()["paused"] is False
    assert resumed == []
