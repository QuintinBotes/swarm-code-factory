"""Which pauses hold work where, and the ``SCF_AUTONOMY_DISABLED`` override (#610)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scf_db.base import Base
from scf_db.factory_pause import autonomy_disabled, autonomy_stopped, pauses_in_force, target_repos
from scf_db.models import FactoryPause, FactoryStop, RepositoryConnection, Workspace

WS = uuid.UUID("00000000-0000-0000-0000-000000000610")
OTHER = uuid.UUID("00000000-0000-0000-0000-000000000611")
NOW = datetime(2026, 12, 10, tzinfo=UTC)
COMMON: dict[str, Any] = {
    "reason": "r",
    "paused_by": "user:a",
    "paused_at": NOW,
    "cancel_in_flight": False,
}


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    monkeypatch.delenv("SCF_AUTONOMY_DISABLED", raising=False)
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:
        s.add_all([Workspace(id=WS, name="A", slug="a"), Workspace(id=OTHER, name="B", slug="b")])
        s.flush()
        s.add_all(
            RepositoryConnection(workspace_id=ws, repo_id="acme/app", name="Acme/App")
            for ws in (WS, OTHER)
        )
        s.commit()
        yield s
    engine.dispose()


def test_a_workspace_pause_holds_all_of_that_workspace_only(session: Session) -> None:
    assert pauses_in_force(session, WS, ["acme/app"]) == []
    row = FactoryPause(workspace_id=WS, **COMMON)
    session.add(row)
    session.commit()

    assert pauses_in_force(session, WS) == [row]
    assert pauses_in_force(session, WS, ["acme/other"]) == [row]
    assert pauses_in_force(session, OTHER, ["acme/app"]) == []

    row.resumed_at, row.resumed_by = NOW, "user:a"
    session.commit()
    assert pauses_in_force(session, WS) == []


def test_a_repository_pause_holds_that_repository_only(session: Session) -> None:
    mine = session.query(RepositoryConnection).filter_by(workspace_id=WS).one()
    session.add(FactoryPause(workspace_id=WS, repository_connection_id=mine.id, **COMMON))
    session.commit()

    assert pauses_in_force(session, WS, ["ACME/app"])  # a name matches whatever its case
    assert not pauses_in_force(session, WS, ["acme/other"])
    assert not pauses_in_force(session, WS)
    assert not pauses_in_force(session, OTHER, ["acme/app"])


def test_the_global_stop_holds_every_workspace(session: Session) -> None:
    session.add(FactoryStop(**COMMON))
    session.commit()
    assert pauses_in_force(session, WS) and pauses_in_force(session, OTHER)


def test_one_pause_is_in_force_at_a_scope(session: Session) -> None:
    session.add(FactoryPause(workspace_id=WS, **COMMON))
    session.commit()
    session.add(FactoryPause(workspace_id=WS, **COMMON))
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()
    # Once it ends, the scope may be paused again, and the first stays as history.
    session.query(FactoryPause).one().resumed_at = NOW
    session.commit()
    session.add(FactoryPause(workspace_id=WS, **COMMON))
    session.commit()
    assert session.query(FactoryPause).count() == 2


@pytest.mark.parametrize(
    ("value", "disabled"),
    [
        (None, False),
        ("", False),
        ("0", False),
        ("false", False),
        ("OFF", False),
        ("1", True),
        ("true", True),
        ("ture", True),  # a typo must not turn autonomy on
    ],
)
def test_the_environment_forces_supervised(
    session: Session, monkeypatch: pytest.MonkeyPatch, value: str | None, disabled: bool
) -> None:
    if value is not None:
        monkeypatch.setenv("SCF_AUTONOMY_DISABLED", value)
    assert autonomy_disabled() is disabled
    assert autonomy_stopped(session, WS) is disabled


def test_the_repositories_of_a_task() -> None:
    assert target_repos([{"repo": "acme/app"}, {"repo": ""}, "x"]) == ["acme/app"]
    assert target_repos(None) == []
