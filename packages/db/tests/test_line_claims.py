"""File claims and the integration slot of parallel line runs (#183).

The rules run on SQLite and on Postgres; the races only on Postgres, where two
sessions really run at once (they skip, parked, without one).
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from scf_db.base import Base
from scf_db.line_claims import (
    CLAIM_LEASE,
    SLOT_LEASE,
    active_claims,
    claim_paths,
    release_run,
    release_slot,
    renew_claims,
    take_slot,
)
from scf_db.models import LinePathClaim, Project, Task, WorkflowRun, Workspace

REPO = "acme/app"
NOW = datetime(2026, 12, 3, 12, tzinfo=UTC)


def _factory(engine: Engine) -> Iterator[sessionmaker[Session]]:
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    finally:
        Base.metadata.drop_all(engine)


@pytest.fixture
def sqlite() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    yield from _factory(engine)
    engine.dispose()


@pytest.fixture
def postgres(pg_engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield from _factory(pg_engine)


@pytest.fixture(params=["sqlite", "postgres"])
def factory(request: pytest.FixtureRequest) -> sessionmaker[Session]:
    return request.getfixturevalue(request.param)


def _runs(factory: sessionmaker[Session], n: int = 2) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """A workspace and ``n`` workflow runs in it, each of its own task."""
    with factory() as s:
        ws = Workspace(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")
        s.add(ws)
        s.flush()
        project = Project(workspace_id=ws.id, name="Core", key=f"C{uuid.uuid4().hex[:4]}")
        s.add(project)
        s.flush()
        runs = []
        for i in range(n):
            task = Task(workspace_id=ws.id, project_id=project.id, key=f"C-{i}", title="t")
            s.add(task)
            s.flush()
            run = WorkflowRun(workspace_id=ws.id, task_id=task.id, engine_backend="temporal")
            s.add(run)
            s.flush()
            runs.append(run.id)
        s.commit()
        return ws.id, runs


def _claim(
    factory: sessionmaker[Session],
    ws: uuid.UUID,
    run: uuid.UUID,
    paths: set[str],
    *,
    repo: str = REPO,
    now: datetime = NOW,
) -> uuid.UUID | None:
    with factory() as s:
        other = claim_paths(s, workspace_id=ws, repo=repo, run_id=run, paths=paths, now=now)
        s.commit()
        return other


def _held(factory: sessionmaker[Session], ws: uuid.UUID, now: datetime = NOW) -> set[tuple]:
    with factory() as s:
        return {(c.workflow_run_id, c.path) for c in active_claims(s, ws, REPO, now)}


def test_a_claim_records_the_run_paths_and_an_overlap_names_the_holder(
    factory: sessionmaker[Session],
) -> None:
    """Criteria 1 and 2: recorded per repository; an overlap names the holder, records nothing."""
    ws, (a, b) = _runs(factory)
    assert _claim(factory, ws, a, {"src/app.py", "README.md"}) is None
    assert _held(factory, ws) == {(a, "README.md"), (a, "src/app.py")}

    assert _claim(factory, ws, b, {"docs/x.md", "src/app.py"}) == a
    assert _held(factory, ws) == {(a, "README.md"), (a, "src/app.py")}  # b recorded nothing

    # Exact comparison: a directory, a prefix or a sibling is another path.
    assert _claim(factory, ws, b, {"src", "src/app.py.bak", "src/app.pyc", "readme.md"}) is None
    # The same paths in another repository are another claim.
    assert _claim(factory, ws, b, {"src/app.py"}, repo="acme/other") is None
    # Claiming again replaces the run's own claim: it no longer holds what it dropped.
    assert _claim(factory, ws, a, {"README.md"}) is None
    assert _claim(factory, ws, b, {"src/app.py"}) is None


def test_another_workspace_claims_are_not_seen(factory: sessionmaker[Session]) -> None:
    ws, (a,) = _runs(factory, 1)
    other_ws, (b,) = _runs(factory, 1)
    assert _claim(factory, ws, a, {"x.py"}) is None
    assert _claim(factory, other_ws, b, {"x.py"}) is None
    assert _held(factory, other_ws) == {(b, "x.py")}


def test_claims_lapse_unless_renewed_and_go_when_the_run_is_released(
    factory: sessionmaker[Session],
) -> None:
    """Criterion 4: a run that stops moving blocks no one once its lease ends."""
    ws, (a, b) = _runs(factory)
    assert _claim(factory, ws, a, {"x.py"}) is None
    later = NOW + CLAIM_LEASE - timedelta(minutes=1)
    with factory() as s:
        renew_claims(s, a, later)  # a station of the run started
        s.commit()
    assert _claim(factory, ws, b, {"x.py"}, now=NOW + CLAIM_LEASE) == a  # renewed: still held
    after = later + CLAIM_LEASE
    assert _claim(factory, ws, b, {"x.py"}, now=after) is None  # lapsed: a crashed run's

    assert _claim(factory, ws, a, {"y.py"}, now=after) is None
    with factory() as s:
        release_run(s, a)  # the run finished or was cancelled
        s.commit()
        assert (
            s.scalars(select(LinePathClaim).where(LinePathClaim.workflow_run_id == a)).all() == []
        )


def _take(factory: sessionmaker[Session], ws: uuid.UUID, run: uuid.UUID, now: datetime = NOW):
    with factory() as s:
        held = take_slot(s, workspace_id=ws, repo=REPO, run_id=run, now=now)
        s.commit()
        return held


def test_the_integration_slot_has_one_holder_until_released_or_lapsed(
    factory: sessionmaker[Session],
) -> None:
    """Criterion 5 and 7: one holder per repository; free again on release or lease end."""
    ws, (a, b) = _runs(factory)
    assert _take(factory, ws, a)
    assert not _take(factory, ws, b)
    assert _take(factory, ws, a)  # its own again: a retry renews it
    with factory() as s:
        release_slot(s, workspace_id=ws, repo=REPO, run_id=b)  # not b's to give up
        s.commit()
    assert not _take(factory, ws, b)
    with factory() as s:
        release_slot(s, workspace_id=ws, repo=REPO, run_id=a)
        s.commit()
    assert _take(factory, ws, b)
    assert _take(factory, ws, a, now=NOW + SLOT_LEASE)  # b's worker died: its lease ended
    with factory() as s:
        release_run(s, a)
        s.commit()
    assert _take(factory, ws, b, now=NOW + SLOT_LEASE)


# --------------------------------------------------------------------------- #
# Criterion 3 and 5 on Postgres: two sessions at once                          #
# --------------------------------------------------------------------------- #


@pytest.mark.postgres
def test_concurrent_overlapping_claims_never_both_succeed(
    postgres: sessionmaker[Session],
) -> None:
    ws, (a, b) = _runs(postgres)
    result: list[uuid.UUID | None] = []

    def second() -> None:
        with postgres() as s:
            result.append(
                claim_paths(s, workspace_id=ws, repo=REPO, run_id=b, paths={"x.py"}, now=NOW)
            )
            s.commit()

    thread = threading.Thread(target=second)
    with postgres() as first:  # closed (rolled back) whatever happens, so nothing hangs
        assert (
            claim_paths(first, workspace_id=ws, repo=REPO, run_id=a, paths={"x.py"}, now=NOW)
            is None
        )
        thread.start()
        thread.join(timeout=1.0)
        blocked = thread.is_alive()  # it waits for the first claim's transaction to decide
        first.commit()
    thread.join(timeout=30)
    assert blocked
    assert result == [a]
    assert _held(postgres, ws) == {(a, "x.py")}


@pytest.mark.postgres
@pytest.mark.parametrize("slot_row", [False, True], ids=["first_turn", "row_exists"])
def test_concurrent_takes_of_the_slot_never_both_succeed(
    postgres: sessionmaker[Session], slot_row: bool
) -> None:
    ws, (a, b, c) = _runs(postgres, 3)
    if slot_row:  # a free slot row, left by an earlier turn
        assert _take(postgres, ws, c)
        with postgres() as s:
            release_slot(s, workspace_id=ws, repo=REPO, run_id=c)
            s.commit()
    result: list[bool] = []
    thread = threading.Thread(target=lambda: result.append(_take(postgres, ws, b)))
    with postgres() as first:
        assert take_slot(first, workspace_id=ws, repo=REPO, run_id=a, now=NOW)
        thread.start()
        thread.join(timeout=1.0)
        blocked = thread.is_alive()  # it waits on the first take's row until that commits
        first.commit()
    thread.join(timeout=30)
    assert blocked
    assert result == [False]
