"""``GET /workspace/retention`` names the caller's own workspace, to confirm a deletion (#1067)."""

from __future__ import annotations

import uuid
from collections.abc import Callable

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from scf_api.db import get_db
from scf_api.deps import Principal
from scf_api.main import create_app
from scf_contracts import UserRole
from scf_db.models import Workspace, WorkspaceRetention


def test_it_names_only_the_callers_own_workspace(
    agent_session: Session, authenticate_app: Callable[..., FastAPI]
) -> None:
    ours, theirs = (Workspace(name=n, slug=n.lower()) for n in ("Ours", "Theirs"))
    agent_session.add_all([ours, theirs])
    agent_session.flush()
    agent_session.add(WorkspaceRetention(workspace_id=theirs.id, run_log_days=7))
    agent_session.commit()

    def get(workspace_id: uuid.UUID, role: UserRole = UserRole.ADMIN):
        app = create_app()
        authenticate_app(
            app, Principal(user_id=uuid.uuid4(), workspace_id=workspace_id, role=role, scopes=["*"])
        )
        app.dependency_overrides[get_db] = lambda: agent_session
        return TestClient(app).get("/workspace/retention", params={"workspace_id": str(theirs.id)})

    off = {"run_log_days": None, "index_days": None}
    assert get(ours.id).json() == {**off, "workspace_name": "Ours"}
    assert get(theirs.id).json() == {**off, "run_log_days": 7, "workspace_name": "Theirs"}
    refused = get(ours.id, UserRole.MEMBER)
    assert refused.status_code == 403 and "Ours" not in refused.text
