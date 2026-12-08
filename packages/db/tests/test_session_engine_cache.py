"""#513: repeated session factories share one engine (and pool) per process and URL."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from scf_db import session as session_mod


@pytest.fixture
def db_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite:///{tmp_path / 'a.db'}"
    monkeypatch.setenv("FORGE_DATABASE_URL", url)
    return url


def test_repeated_factories_reuse_one_engine_and_pool(db_url: str) -> None:
    engines = set()
    for _ in range(50):
        factory = session_mod.create_session_factory()
        with factory() as s:
            s.execute(text("SELECT 1"))
        engines.add(factory.kw["bind"])
    assert len(engines) == 1
    (engine,) = engines
    assert engine is session_mod.create_db_engine(db_url)
    assert engine.pool.checkedout() == 0


def test_a_different_url_gets_its_own_engine(db_url: str, tmp_path: Path) -> None:
    other = session_mod.create_db_engine(f"sqlite:///{tmp_path / 'b.db'}")
    assert other is not session_mod.create_db_engine()


def test_a_forked_process_does_not_reuse_the_parent_engine(
    db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = session_mod.create_db_engine()
    monkeypatch.setattr(session_mod.os, "getpid", lambda: -1)
    child = session_mod.create_db_engine()
    assert child is not parent
    assert session_mod.create_db_engine() is child


def test_engine_kwargs_give_a_caller_owned_engine(db_url: str) -> None:
    assert session_mod.create_db_engine(echo=False) is not session_mod.create_db_engine()
