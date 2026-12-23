"""Database session dependency injection for the API.

The engine and session factory are created lazily (cached) from
:class:`~scf_api.settings.Settings`, so importing this module never opens a
connection — Phase-0 stub routes return before ever requesting a session, and
unit tests run without a live Postgres.
"""

from __future__ import annotations

from collections.abc import Iterator
from functools import lru_cache
from typing import Any

from sqlalchemy import Engine, event
from sqlalchemy.orm import Session, sessionmaker

from scf_api.settings import get_settings
from scf_db import create_db_engine, create_session_factory


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    """Return the process-wide SQLAlchemy engine built from settings."""
    settings = get_settings()
    return create_db_engine(settings.database_url, pool_pre_ping=True)


#: Seconds a request waits for a lock. One that waits keeps a pooled connection, and the pool
#: serves every workspace: a long deletion of one (#949) must not hold up the others.
LOCK_TIMEOUT_SECONDS = 3


def _set_lock_timeout(connection: Any, _record: object) -> None:
    with connection.cursor() as cursor:
        cursor.execute(f"SET lock_timeout = '{LOCK_TIMEOUT_SECONDS}s'")
    connection.commit()  # a rollback would undo it


def limit_lock_waits(engine: Engine) -> None:
    """For the API process only: a worker task may wait. ``main`` answers 503 for it."""
    if engine.dialect.name == "postgresql":
        event.listen(engine, "connect", _set_lock_timeout)


@lru_cache(maxsize=1)
def get_session_factory() -> sessionmaker[Session]:
    """Return the process-wide ``sessionmaker`` bound to :func:`get_engine`."""
    return create_session_factory(get_engine())


def get_db() -> Iterator[Session]:
    """FastAPI dependency: yield a session and always close it afterwards."""
    factory = get_session_factory()
    session = factory()
    try:
        yield session
    finally:
        session.close()
