"""``GET /workspace/export``: everything a workspace holds, and none of its secrets (#949)."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import LargeBinary, select, update
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal, get_settings
from scf_api.main import create_app
from scf_api.services.workspace_export import DERIVED_COLUMNS, PRIVATE_TABLES, SECRET_COLUMNS
from scf_api.settings import Settings
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import AuditLog, Task
from scf_db.testing import seed_workspace
from scf_db.workspace_tables import owned_tables

pytestmark = pytest.mark.usefixtures("pg_engine")

TOKEN = "ghp_" + "a1B2" * 9


@pytest.fixture
def factory(pg_engine) -> Iterator[sessionmaker[Session]]:
    Base.metadata.create_all(pg_engine)
    try:
        yield sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)
    finally:
        Base.metadata.drop_all(pg_engine)


@pytest.fixture
def two(pg_engine, factory: sessionmaker[Session]) -> list[tuple[uuid.UUID, dict[str, uuid.UUID]]]:
    """Two workspaces, each with a row in every table."""
    with pg_engine.begin() as connection:
        return [seed_workspace(connection, name) for name in ("ws-mine", "ws-other")]


@pytest.fixture
def export(
    factory: sessionmaker[Session], authenticate_app: Callable[..., FastAPI], tmp_path: Path
) -> Callable[..., Any]:
    def _export(seeded: Any, role: UserRole = UserRole.ADMIN) -> Any:
        workspace_id, ids = seeded
        app = create_app()
        authenticate_app(
            app,
            Principal(
                user_id=ids["app_user"],
                workspace_id=workspace_id,
                role=role,
                email="test@scf.local",
                auth_method="test",
                scopes=["*"],
            ),
        )

        def _get_db() -> Iterator[Session]:
            with factory() as session:
                yield session

        app.dependency_overrides[get_db] = _get_db
        app.dependency_overrides[get_settings] = lambda: Settings(spec_root=str(tmp_path))
        return TestClient(app).get("/workspace/export")

    return _export


def test_every_table_is_in_it_and_nothing_of_another_workspace(
    export: Callable[..., Any], two: Any, tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    for (workspace_id, _), text in zip(two, ("my spec", "their spec"), strict=True):
        (tmp_path / str(workspace_id)).mkdir()
        (tmp_path / str(workspace_id) / "spec.md").write_text(text)

    response = export(two[0])

    assert response.status_code == 200
    header, *body, end = [json.loads(line) for line in response.text.splitlines()]
    rows = [line for line in body if "row" in line]
    # A chat is only for the person who had it, with what it asked a database.
    assert {line["table"] for line in rows} == {t.name for t in owned_tables()} - PRIVATE_TABLES
    assert header["left_out"].keys() >= PRIVATE_TABLES
    assert header["workspace"]["name"] == "ws-mine"
    assert end == {"end": True, "rows": len(rows), "files": 1}
    assert body[-1] == {"file": "specs/spec.md", "text": "my spec"}
    assert "ws-other" not in response.text
    assert not [i for i in {two[1][0], *two[1][1].values()} if str(i) in response.text]
    with factory() as session:
        audited = session.scalars(select(AuditLog.action).where(AuditLog.seq.is_not(None)))
        assert "workspace.exported" in audited.all()


def test_no_secret_is_in_it(
    export: Callable[..., Any], two: Any, factory: sessionmaker[Session]
) -> None:
    with factory() as session:
        session.execute(
            update(Task)
            .where(Task.id == two[0][1]["task"])
            .values(
                description=f"use {TOKEN}",
                knowledge_scope={"password": "hunter2-hunter2", "n": [TOKEN], "max_tokens": 7},
            )
        )
        session.commit()
    text = export(two[0]).text
    assert TOKEN not in text and "hunter2" not in text
    assert '"max_tokens":7' in text  # a count is not a secret
    for line in map(json.loads, text.splitlines()):
        if "row" in line:
            assert not line["row"].keys() & SECRET_COLUMNS.get(line["table"], set())


#: Columns whose name reads like a credential and that a person looked at.
NOT_SECRET = re.compile(
    # Hashes of content and of the audit chain, ids and names, counts, public parts.
    r"(content|payload|entry|prev|last|leaf|manifest|inbound|outbound|text)_hash(es)?$"
    r"|(^|_)tokens(_used)?$|^token_(count|usage)$|^sign_authn_requests$"
    r"|^(key|keyid|key_version|auth_type|auth_provider|auth_subject|public_key)$"
    r"|(type|spec|dedup|idempotency|source|predicate|project|external|target)_key$"
    r"|_endpoint$|^key_column$|^sp_cert_pem$|^idp_x509_certs$|^authorisation_id$|^change_token$"
)
_CREDENTIAL = re.compile(r"secret|token|hash|cipher|passw|credential|key(_|$)|cert|auth", re.I)


def test_a_new_column_that_looks_like_a_secret_must_be_looked_at() -> None:
    unknown = []
    for table in owned_tables():
        left_out = SECRET_COLUMNS.get(table.name, set()) | DERIVED_COLUMNS.get(table.name, set())
        assert left_out <= set(table.c.keys())
        for column in table.columns:
            if column.name in left_out or isinstance(column.type, LargeBinary):
                continue
            if _CREDENTIAL.search(column.name) and not NOT_SECRET.search(column.name):
                unknown.append(f"{table.name}.{column.name}")
    assert unknown == []


def test_only_an_admin_may(export: Callable[..., Any], two: Any) -> None:
    for role in (UserRole.MEMBER, UserRole.VIEWER):
        assert export(two[0], role).status_code == 403
