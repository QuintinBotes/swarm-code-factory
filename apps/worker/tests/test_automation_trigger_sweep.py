"""The sweep dispatches a stored automation trigger whose message was lost, once (#415).

Runs on SQLite and on Postgres; the lock that keeps two messages for one trigger
from running its actions twice is proven on Postgres only.
"""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_contracts.automation import AutomationTriggerEnvelope
from scf_db.models import (
    AutomationExecution,
    AutomationRule,
    AutomationTrigger,
    Project,
    Task,
    Workspace,
)
from scf_worker.beat import AUTOMATION_SWEEP_TASK, BEAT_SCHEDULE
from scf_worker.celery_app import celery_app
from scf_worker.tasks import automations
from scf_worker.tasks.automations import (
    dispatch_due_scheduled_automations,
    process_trigger,
    sweep_stored_triggers,
)

TICK = datetime(2026, 7, 10, 9, 0, tzinfo=UTC)
AGE = timedelta(minutes=5)


class _Broker:
    """Records messages; ``fail_after`` makes the broker go away."""

    def __init__(self, fail_after: int | None = None) -> None:
        self.sent: list[AutomationTriggerEnvelope] = []
        self.fail_after = fail_after

    def dispatch(self, envelope: AutomationTriggerEnvelope) -> None:
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise ConnectionError("broker down")
        self.sent.append(envelope)


def _seed(factory: sessionmaker[Session], *, tasks: int = 1) -> None:
    ws = uuid.uuid4()
    with factory() as session:
        session.add(Workspace(id=ws, name="Acme", slug=f"acme-{ws.hex[:8]}"))
        session.flush()
        project = Project(workspace_id=ws, name="Core", key="CORE")
        session.add(project)
        session.flush()
        for n in range(tasks):
            session.add(
                Task(workspace_id=ws, project_id=project.id, key=f"CORE-{n}", title=f"task {n}")
            )
        session.add(
            AutomationRule(
                workspace_id=ws,
                name="Morning bump",
                trigger_type="scheduled",
                trigger_config={"cron": "0 9 * * *"},
                condition={"op": "and", "conditions": []},
                actions=[{"type": "set_priority", "priority": "high"}],
            )
        )
        session.commit()


def _sweep(factory: sessionmaker[Session], broker: _Broker, *, after: timedelta) -> int:
    """Sweep ``after`` the triggers were stored."""
    return sweep_stored_triggers(
        factory, now=datetime.now(UTC) + after, older_than=AGE, dispatcher=broker
    )


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False)


def _triggers(factory: sessionmaker[Session]) -> list[AutomationTrigger]:
    with factory() as session:
        return list(session.scalars(select(AutomationTrigger)))


def test_a_lost_trigger_is_dispatched_once_and_a_second_sweep_dispatches_nothing(
    factory: sessionmaker[Session],
) -> None:
    _seed(factory)
    with pytest.raises(ConnectionError):
        dispatch_due_scheduled_automations(factory, now=TICK, dispatcher=_Broker(fail_after=0))

    broker = _Broker()
    assert _sweep(factory, broker, after=timedelta(0)) == 0  # its message may still arrive
    assert _sweep(factory, broker, after=AGE * 2) == 1
    assert _sweep(factory, broker, after=AGE * 4) == 0  # also before anything processed it
    assert len(broker.sent) == 1

    [execution] = process_trigger(factory, broker.sent[0])
    assert execution.trigger_event_id == broker.sent[0].trigger_event_id
    assert process_trigger(factory, broker.sent[0]) == []


def test_a_processed_trigger_is_not_swept_and_goes_after_thirty_days(
    factory: sessionmaker[Session],
) -> None:
    _seed(factory)
    broker = _Broker()
    dispatch_due_scheduled_automations(factory, now=TICK, dispatcher=broker)
    assert len(process_trigger(factory, broker.sent[0])) == 1

    late = _Broker()
    assert _sweep(factory, late, after=timedelta(days=29)) == 0
    assert len(_triggers(factory)) == 1
    assert _sweep(factory, late, after=timedelta(days=31)) == 0
    assert _triggers(factory) == []
    assert late.sent == []


def test_a_trigger_no_rule_listens_to_any_more_is_closed_without_a_message(
    factory: sessionmaker[Session],
) -> None:
    _seed(factory)
    dispatch_due_scheduled_automations(factory, now=TICK, dispatcher=_Broker())
    with factory() as session:
        session.scalars(select(AutomationRule)).one().enabled = False
        session.commit()

    broker = _Broker()
    assert _sweep(factory, broker, after=AGE * 2) == 0
    assert broker.sent == []
    assert _triggers(factory)[0].processed_at is not None


def test_a_sweep_the_broker_fails_halfway_leaves_only_the_rest_to_the_next(
    factory: sessionmaker[Session],
) -> None:
    _seed(factory, tasks=3)
    dispatch_due_scheduled_automations(factory, now=TICK, dispatcher=_Broker())

    first = _Broker(fail_after=1)
    with pytest.raises(ConnectionError):
        _sweep(factory, first, after=AGE * 2)
    second = _Broker()
    assert _sweep(factory, second, after=AGE * 2) == 2
    assert len({e.trigger_event_id for e in first.sent + second.sent}) == 3


def test_the_same_tick_run_twice_stores_each_trigger_once(factory: sessionmaker[Session]) -> None:
    _seed(factory, tasks=2)
    dispatch_due_scheduled_automations(factory, now=TICK, dispatcher=_Broker())
    dispatch_due_scheduled_automations(factory, now=TICK, dispatcher=_Broker())
    assert len(_triggers(factory)) == 2


def test_the_beat_runs_the_registered_sweep_which_takes_no_arguments(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(factory)
    dispatch_due_scheduled_automations(factory, now=TICK, dispatcher=_Broker())
    broker = _Broker()
    monkeypatch.setattr(automations, "_session_factory", lambda: factory)
    monkeypatch.setattr(automations, "CeleryAutomationDispatcher", lambda: broker)
    monkeypatch.setenv("SCF_AUTOMATION_SWEEP_AFTER_SECONDS", "-60")

    [entry] = [e for e in BEAT_SCHEDULE.values() if e["task"] == AUTOMATION_SWEEP_TASK]
    assert entry["schedule"] == 300.0
    assert celery_app.tasks[AUTOMATION_SWEEP_TASK]() == 1
    assert len(broker.sent) == 1


@pytest.mark.postgres
def test_two_messages_for_one_trigger_run_its_actions_once(pg_database: Engine) -> None:
    factory = sessionmaker(bind=pg_database, expire_on_commit=False)
    _seed(factory)
    broker = _Broker()
    dispatch_due_scheduled_automations(factory, now=TICK, dispatcher=broker)

    start = threading.Barrier(4)
    ran: list[AutomationExecution] = []

    def consume() -> None:
        start.wait()
        ran.extend(process_trigger(factory, broker.sent[0]))

    threads = [threading.Thread(target=consume) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(ran) == 1


@pytest.mark.postgres
def test_two_sweeps_at_once_dispatch_a_lost_trigger_once(pg_database: Engine) -> None:
    factory = sessionmaker(bind=pg_database, expire_on_commit=False)
    _seed(factory, tasks=5)
    dispatch_due_scheduled_automations(factory, now=TICK, dispatcher=_Broker())

    broker = _Broker()
    start = threading.Barrier(4)

    def sweep() -> None:
        start.wait()
        _sweep(factory, broker, after=AGE * 2)

    threads = [threading.Thread(target=sweep) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(broker.sent) == len({e.trigger_event_id for e in broker.sent}) == 5
