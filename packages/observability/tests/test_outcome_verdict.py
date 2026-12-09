"""An outcome verdict for each landed change (#228)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from scf_db.base import Base
from scf_db.models import AgentRun, ChangeOutcome, ChangeVerdict, Project, Workspace
from scf_db.models.deployment import Deployment, Environment, EnvironmentPipeline
from scf_db.models.planning import Incident
from scf_obs.outcome import ChangeSignals, SqlOutcomeStore, decide_verdict
from scf_obs.outcome.verdict import window_for

T0 = datetime(2026, 7, 1, 9, tzinfo=UTC)
DAY = timedelta(days=1)
WEEK = 7 * DAY
DEP = uuid.uuid4()


def _signals(**overrides: Any) -> ChangeSignals:
    fields: dict[str, Any] = {
        "deployed_at": T0,
        "deployment_id": DEP,
        "health_checked": True,
        "health_passed": True,
    }
    return ChangeSignals(**(fields | overrides))


def _signal_names(verdict: Any) -> list[str]:
    return [e.signal for e in verdict.evidence]


# --- the rule ------------------------------------------------------------------ #


@pytest.mark.parametrize(
    ("signal", "overrides"),
    [
        ("rolled_back", {"rolled_back_at": T0 + DAY}),
        ("reverted", {"reverted_at": T0 + 2 * DAY, "reverted_by_pr": 12}),
        ("incident", {"incidents": [(uuid.uuid4(), T0 + 3 * DAY)]}),
    ],
)
def test_a_failure_signal_inside_the_window_fails_the_change_and_names_itself(
    signal: str, overrides: dict[str, Any]
) -> None:
    for now in (T0 + 4 * DAY, T0 + 30 * DAY):  # while the window is open, and after
        verdict = decide_verdict(_signals(**overrides), now=now, window=WEEK)
        assert (verdict.verdict, _signal_names(verdict)) == ("failed", [signal])


def test_every_failure_signal_is_named() -> None:
    incident = uuid.uuid4()
    verdict = decide_verdict(
        _signals(
            rolled_back_at=T0 + DAY,
            reverted_at=T0 + DAY,
            reverted_by_pr=12,
            incidents=[(incident, T0 + DAY)],
        ),
        now=T0 + 2 * DAY,
        window=WEEK,
    )
    assert _signal_names(verdict) == ["rolled_back", "reverted", "incident"]
    assert [e.ref for e in verdict.evidence] == [str(DEP), "#12", str(incident)]


def test_a_signal_after_the_window_closed_does_not_fail_the_change() -> None:
    late = _signals(reverted_at=T0 + 8 * DAY, incidents=[(uuid.uuid4(), T0 + 9 * DAY)])
    assert decide_verdict(late, now=T0 + 10 * DAY, window=WEEK).verdict == "worked"


def test_worked_needs_a_closed_window_and_a_passed_health_check() -> None:
    verdict = decide_verdict(_signals(), now=T0 + WEEK, window=WEEK)
    assert (verdict.verdict, _signal_names(verdict)) == (
        "worked",
        ["health_passed", "window_closed"],
    )
    assert decide_verdict(
        _signals(), now=T0 + WEEK - timedelta(seconds=1), window=WEEK
    ).verdict == ("pending")


@pytest.mark.parametrize(
    ("overrides", "verdict", "signal"),
    [
        ({}, "pending", "window_open"),
        ({"deployed_at": None}, "unmeasured", "no_deployment"),
        ({"health_checked": False, "health_passed": True}, "unmeasured", "no_health_check"),
        ({"health_passed": False}, "unmeasured", "health_not_passed"),
    ],
)
def test_pending_and_unmeasured_are_never_worked(
    overrides: dict[str, Any], verdict: str, signal: str
) -> None:
    now = T0 + 3 * DAY if verdict == "pending" else T0 + 30 * DAY
    decided = decide_verdict(_signals(**overrides), now=now, window=WEEK)
    assert (decided.verdict, _signal_names(decided)) == (verdict, [signal])


def test_the_window_is_seven_days_unless_the_project_sets_it() -> None:
    assert window_for(None) == window_for({}) == WEEK
    assert window_for({"outcome_window_days": 2}) == 2 * DAY
    for invalid in (0, -1, "3", True, None):
        assert window_for({"outcome_window_days": invalid}) == WEEK


# --- the store ------------------------------------------------------------------ #


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    engine.dispose()


def _world(
    session: Session, *, window_days: int | None = None, check: str = "http"
) -> dict[str, Any]:
    ws = Workspace(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")
    session.add(ws)
    session.flush()
    settings = {} if window_days is None else {"outcome_window_days": window_days}
    project = Project(
        workspace_id=ws.id, name="P", key=f"O{uuid.uuid4().hex[:4]}", settings=settings
    )
    session.add(project)
    session.flush()
    pipeline = EnvironmentPipeline(workspace_id=ws.id, project_id=project.id, repo_id="o/r")
    session.add(pipeline)
    session.flush()
    env = Environment(
        workspace_id=ws.id,
        pipeline_id=pipeline.id,
        name="prod",
        rank=0,
        health_check={"kind": check},
    )
    session.add(env)
    session.flush()
    return {"ws": ws.id, "project": project.id, "pipeline": pipeline.id, "env": env.id}


def _shipped(session: Session, world: dict[str, Any], number: int, **deployment: Any) -> Any:
    run = AgentRun(workspace_id=world["ws"])
    session.add(run)
    session.flush()
    change = ChangeOutcome(
        workspace_id=world["ws"],
        agent_run_id=run.id,
        repo_full_name="o/r",
        pr_number=number,
        outcome="landed",
        outcome_at=T0 - DAY + number * timedelta(minutes=1),
    )
    session.add(change)
    dep = None
    if deployment.pop("deployed", True):
        dep = Deployment(
            workspace_id=world["ws"],
            project_id=world["project"],
            pipeline_id=world["pipeline"],
            environment_id=world["env"],
            environment_name="prod",
            repo_id="o/r",
            commit_sha="a" * 40,
            initiated_by="agent",
            agent_run_id=run.id,
            **({"state": "succeeded", "health_status": "passing", "finished_at": T0} | deployment),
        )
        session.add(dep)
    session.flush()
    return change, dep


def _verdicts(factory: sessionmaker[Session]) -> dict[int, ChangeVerdict]:
    with factory() as session:
        rows = session.execute(
            select(ChangeOutcome.pr_number, ChangeVerdict).join(
                ChangeVerdict, ChangeVerdict.change_outcome_id == ChangeOutcome.id
            )
        ).tuples()
        return dict(rows.all())


def test_the_sweep_gives_each_change_one_verdict_and_is_idempotent(factory) -> None:
    with factory() as session:
        world = _world(session)
        _shipped(session, world, 1)
        _shipped(session, world, 2, deployed=False)
        session.commit()
    store = SqlOutcomeStore(factory)

    assert store.sweep(now=T0 + DAY) == 2
    assert {n: v.verdict for n, v in _verdicts(factory).items()} == {
        1: "pending",
        2: "unmeasured",
    }
    before = {n: (v.verdict, v.decided_at, v.updated_at) for n, v in _verdicts(factory).items()}
    assert store.sweep(now=T0 + 2 * DAY) == 0
    after = {n: (v.verdict, v.decided_at, v.updated_at) for n, v in _verdicts(factory).items()}
    assert after == before


def test_a_changed_verdict_keeps_the_earlier_one_in_history(factory) -> None:
    with factory() as session:
        world = _world(session)
        _, dep = _shipped(session, world, 1)
        session.commit()
    store = SqlOutcomeStore(factory)
    store.sweep(now=T0 + DAY)
    with factory() as session:
        session.add(
            Incident(
                workspace_id=world["ws"],
                project_id=world["project"],
                key="INC-1",
                title="errors",
                deployment_id=dep.id,
                detected_at=T0 + 2 * DAY,
            )
        )
        session.commit()

    assert store.sweep(now=T0 + 3 * DAY) == 1
    verdict = _verdicts(factory)[1]
    assert (verdict.verdict, [e["signal"] for e in verdict.evidence]) == ("failed", ["incident"])
    assert [(h["verdict"], h["evidence"][0]["signal"]) for h in verdict.history] == [
        ("pending", "window_open")
    ]
    assert store.sweep(now=T0 + 30 * DAY) == 0  # failed is settled


def test_an_unlinked_incident_leaves_the_verdict_and_the_evidence_that_still_holds(
    factory,
) -> None:
    """#483: a change failed by a rollback and an incident stays failed without the incident."""
    with factory() as session:
        world = _world(session)
        _, dep = _shipped(session, world, 1, state="rolled_back")
        incident = Incident(
            workspace_id=world["ws"],
            project_id=world["project"],
            key="INC-1",
            title="errors",
            deployment_id=dep.id,
            detected_at=T0 + DAY,
        )
        session.add(incident)
        session.commit()
    store = SqlOutcomeStore(factory)
    store.sweep(now=T0 + 2 * DAY)
    assert [e["signal"] for e in _verdicts(factory)[1].evidence] == ["rolled_back", "incident"]

    with factory() as session:
        session.get(Incident, incident.id).deployment_id = None
        session.commit()
    assert store.sweep(now=T0 + 3 * DAY) == 1
    verdict = _verdicts(factory)[1]
    assert (verdict.verdict, [e["signal"] for e in verdict.evidence]) == ("failed", ["rolled_back"])
    assert [h["verdict"] for h in verdict.history] == ["failed"]
    assert store.sweep(now=T0 + 30 * DAY) == 0


def test_rollbacks_reverts_and_the_project_window_reach_the_verdict(factory) -> None:
    with factory() as session:
        world = _world(session, window_days=2)
        _shipped(session, world, 1)  # worked once its two-day window closes
        _shipped(session, world, 2, state="rolled_back", health_status="failing")
        _, parent = _shipped(session, world, 3)
        session.add(
            Deployment(
                workspace_id=world["ws"],
                project_id=world["project"],
                pipeline_id=world["pipeline"],
                environment_id=world["env"],
                environment_name="prod",
                repo_id="o/r",
                commit_sha="b" * 40,
                initiated_by="someone",
                kind="rollback",
                rollback_of=parent.id,
                state="succeeded",
                finished_at=T0 + DAY,
            )
        )
        reverted, _ = _shipped(session, world, 4)
        reverted.reverted_at, reverted.reverted_by_pr_number = T0 + DAY, 99
        unchecked = _world(session, check="none")
        _shipped(session, unchecked, 5)
        session.commit()

    SqlOutcomeStore(factory).sweep(now=T0 + 3 * DAY)
    got = {n: (v.verdict, [e["signal"] for e in v.evidence]) for n, v in _verdicts(factory).items()}
    assert got == {
        1: ("worked", ["health_passed", "window_closed"]),
        2: ("failed", ["rolled_back"]),
        3: ("failed", ["rolled_back"]),
        4: ("failed", ["reverted"]),
        5: ("pending", ["window_open"]),  # its project keeps the seven-day default
    }


def test_a_store_error_leaves_the_previous_verdict_and_is_logged(
    factory, monkeypatch, caplog
) -> None:
    with factory() as session:
        world = _world(session)
        _shipped(session, world, 1)
        session.commit()
    store = SqlOutcomeStore(factory)
    store.sweep(now=T0 + DAY)

    def broken(*_: object) -> None:
        raise OperationalError("SELECT", {}, Exception("connection lost"))

    monkeypatch.setattr(store, "signals", broken)
    assert store.sweep(now=T0 + 30 * DAY) == 0
    assert _verdicts(factory)[1].verdict == "pending"  # never worked
    assert "could not decide outcome verdicts" in caplog.text


def test_recent_lists_this_workspaces_newest_landed_first(factory) -> None:
    with factory() as session:
        mine, theirs = _world(session), _world(session)
        for number in (1, 2, 3):
            _shipped(session, mine, number)
        _shipped(session, theirs, 9)
        session.commit()
    store = SqlOutcomeStore(factory)
    store.sweep(now=T0 + DAY)

    recent = store.recent(workspace_id=mine["ws"], limit=2)
    assert [v.pr_number for v in recent] == [3, 2]
    assert [v.pr_number for v in store.recent(workspace_id=mine["ws"])] == [3, 2, 1]
