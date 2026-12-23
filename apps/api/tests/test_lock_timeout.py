"""A request that waits for a locked row gives its connection back, with a 503 (#949)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, event, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from scf_api import db as api_db
from scf_api.auth.apikeys import APIKeyStore
from scf_api.auth.apikeys_db import DbAPIKeyBackend
from scf_api.main import create_app
from scf_contracts import UserRole
from scf_db.base import Base
from scf_db.models import PlatformAPIKey, Workspace


@pytest.fixture
def tables(pg_engine: Engine) -> Iterator[Engine]:
    Base.metadata.create_all(pg_engine)
    try:
        yield pg_engine
    finally:
        Base.metadata.drop_all(pg_engine)


def test_a_workspace_that_is_being_deleted_does_not_hold_up_the_others(
    tables: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api_db, "LOCK_TIMEOUT_SECONDS", 1)
    # One connection for the whole API: whoever keeps it stops everybody else.
    engine = create_engine(make_url(tables.url), pool_size=1, max_overflow=0, pool_timeout=5)
    api_db.limit_lock_waits(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    keys = APIKeyStore(secret_key=b"lock-timeout-test", backend=DbAPIKeyBackend(factory))
    with factory() as session:
        gone, kept = (Workspace(name=n, slug=f"{n}-lock-949") for n in ("gone", "kept"))
        session.add_all([gone, kept])
        session.commit()
    tokens = {
        row.id: keys.mint(workspace_id=row.id, name="k", role=UserRole.ADMIN)[1]
        for row in (gone, kept)
    }

    app = create_app()

    @app.get("/use-key/{workspace_id}")
    def use_key(workspace_id: uuid.UUID) -> bool:
        return keys.verify(tokens[workspace_id]) is not None

    @app.post("/insert/{workspace_id}")
    def insert(workspace_id: uuid.UUID) -> None:
        keys.mint(workspace_id=workspace_id, name="k2", role=UserRole.ADMIN)

    client = TestClient(app, raise_server_exceptions=False)
    try:
        with Session(tables) as deletion:  # as the worker holds it until it commits
            deletion.scalar(select(Workspace.id).where(Workspace.id == gone.id).with_for_update())
            for key in deletion.scalars(
                select(PlatformAPIKey).where(PlatformAPIKey.workspace_id == gone.id)
            ):
                deletion.delete(key)
            deletion.flush()
            for response in (
                client.get(f"/use-key/{gone.id}"),
                client.post(f"/insert/{gone.id}"),
            ):
                assert response.status_code == 503
                assert response.headers["Retry-After"] == "5"
            assert client.get(f"/use-key/{kept.id}").json() is True
            deletion.rollback()
        assert client.get(f"/use-key/{gone.id}").json() is True
    finally:
        engine.dispose()


def test_the_api_limits_its_own_connections() -> None:
    """At startup, not in ``get_engine``: worker tasks use that too, and may wait."""
    engine = api_db.get_engine()
    if event.contains(engine, "connect", api_db._set_lock_timeout):
        event.remove(engine, "connect", api_db._set_lock_timeout)
    with TestClient(create_app()):
        assert event.contains(engine, "connect", api_db._set_lock_timeout)
