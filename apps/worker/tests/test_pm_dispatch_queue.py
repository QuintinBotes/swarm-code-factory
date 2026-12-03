"""The dispatch queue (#386): labelled issues wait at the run cap and start in order.

* at ``max_active_runs`` an allowed ``issues.labeled`` delivery is queued, once;
* entries are picked by ``priority:<n>`` (configurable prefix), then labelled time;
* an issue whose ``Depends on:`` line names an open issue waits, read from the
  tracker when a slot frees;
* a run that ends starts at most one queued entry through ``maybe_dispatch``; a
  closed or unlabelled issue, or one a guard now refuses, is dropped with why.

Hermetic: in-memory SQLite and the fixtures of ``test_pm_dispatch``. The
Postgres concurrency proof is in ``test_pm_dispatch_postgres``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import test_pm_dispatch as _base
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.services import pm_service as pm_service_module
from scf_api.services.pm_service import PMConnectionService
from scf_contracts import AgentObjective, AgentRunResult, RunStatus
from scf_contracts.enums import Direction
from scf_contracts.pm import ExternalTask, StatusCategory
from scf_contracts.pm import PMProvider as ContractsProvider
from scf_db.models import AgentRun
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_db.models.pm import PMConnection, PMDispatchQueueEntry
from scf_integrations.pm.errors import ExternalNotFound
from scf_worker.agent_runner import _maybe_tracker_writeback
from scf_worker.tasks import pm_dispatch as pm_dispatch_module
from scf_worker.tasks.pm_dispatch import maybe_dispatch, start_next_queued
from scf_worker.tasks.pm_sync import process_webhook

# The base module's database, workspace and connection-service fixtures.
globals().update(
    {name: getattr(_base, name) for name in ("factory", "project_id", "connections", "temporal")}
)

WS_ID = _base.WS_ID
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


class FakeTracker:
    """A GitHub-Issues-shaped adapter over a dict of issues, editable mid-test."""

    provider = ContractsProvider.github_issues

    def __init__(self) -> None:
        self.issues: dict[str, ExternalTask] = {}

    def add(
        self,
        number: str,
        *,
        labels: tuple[str, ...] = ("forge:run",),
        body: str = "Do the thing.",
        closed: bool = False,
    ) -> None:
        self.issues[number] = ExternalTask(
            provider=ContractsProvider.github_issues,
            external_id=number,
            external_key=f"acme/widgets#{number}",
            url=f"https://github.com/acme/widgets/issues/{number}",
            title=f"Issue {number}",
            description_md=body,
            status_name="closed" if closed else "open",
            status_category=StatusCategory.completed if closed else StatusCategory.unstarted,
            labels=list(labels),
            external_updated_at=T0,
        )

    def close(self, number: str) -> None:
        issue = self.issues[number]
        self.issues[number] = issue.model_copy(
            update={"status_name": "closed", "status_category": StatusCategory.completed}
        )

    def map_status(self, value: str, direction: Direction) -> str:
        return StatusCategory.started.value

    def map_priority(self, value: str, direction: Direction) -> str:
        return value

    def map_fields(self, fields: dict, direction: Direction) -> dict:
        return dict(fields)

    async def fetch_external(self, external_id: str) -> ExternalTask:
        if external_id not in self.issues:
            raise ExternalNotFound(external_id)
        return self.issues[external_id]

    async def comment_external(self, external_id: str, body: str) -> str:
        return "1001"


@pytest.fixture
def tracker(monkeypatch: pytest.MonkeyPatch) -> FakeTracker:
    fake = FakeTracker()

    def _build(*args: object, **kwargs: object) -> FakeTracker:
        return fake

    monkeypatch.setattr("scf_integrations.pm.registry.build_adapter", _build)
    monkeypatch.setattr(pm_service_module, "build_adapter", _build)
    return fake


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> list[AgentObjective]:
    """Every run enqueued, by a webhook or by a freed slot (the production seam)."""
    sent: list[AgentObjective] = []
    monkeypatch.setattr(pm_dispatch_module, "_default_run_enqueue", sent.append)
    return sent


def _connection(
    factory: sessionmaker[Session], project_id: uuid.UUID, **dispatch: Any
) -> uuid.UUID:
    config = _base._dispatch_config(**{"max_active_runs": 1, **dispatch})
    return _base._seed_connection(factory, project_id, dispatch=config)


def _label(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    connection_id: uuid.UUID,
    number: str,
    *,
    at: datetime = T0,
    delivery_id: str | None = None,
) -> dict:
    """One ``issues.labeled`` delivery for issue ``number``, received ``at``."""
    delivery_id = delivery_id or f"gh-{number}-{at.timestamp()}"
    row_id = _base._seed_delivery(
        factory,
        connection_id,
        delivery_id=delivery_id,
        external_id=number,
        payload_hash=f"hash-{delivery_id}",
    )
    with factory() as session:
        row = session.get(_base.PMWebhookDelivery, row_id)
        assert row is not None
        row.received_at = at
        session.commit()
    return process_webhook(factory, row_id, connections=connections, payload=_base._payload())


def _entries(
    factory: sessionmaker[Session], *, dropped: bool = False
) -> list[PMDispatchQueueEntry]:
    with factory() as session:
        rows = session.scalars(
            select(PMDispatchQueueEntry).order_by(PMDispatchQueueEntry.labelled_at)
        ).all()
        for row in rows:
            session.expunge(row)
    return [row for row in rows if (row.dropped_at is not None) == dropped]


def _queue(connections: PMConnectionService, connection_id: uuid.UUID) -> list[tuple[str, str]]:
    return [(e.external_id, e.reason) for e in connections.list_queue(WS_ID, connection_id)]


def _issue_of(objective: AgentObjective) -> str:
    return str(objective.context["tracker"]["external_id"])


def _finish_runs(factory: sessionmaker[Session]) -> None:
    with factory() as session:
        for run in session.scalars(select(AgentRun)):
            run.status = DbRunStatus.SUCCEEDED
        session.commit()


def _free_slot(
    factory: sessionmaker[Session], connections: PMConnectionService, run_id: str
) -> None:
    """The worker's terminal hook for a dispatched run: write back, then free the slot."""
    with factory() as session:
        run = session.get(AgentRun, uuid.UUID(run_id))
        assert run is not None
        run.status = DbRunStatus.SUCCEEDED
        context = run.inputs["context"]
        session.commit()
    objective = AgentObjective(objective="done", context=context)
    result = AgentRunResult(run_id=uuid.UUID(run_id), status=RunStatus.SUCCEEDED)
    _maybe_tracker_writeback(
        objective,
        uuid.UUID(run_id),
        WS_ID,
        result,
        session_factory=factory,
        connections=connections,
    )


# --------------------------------------------------------------------------- #
# Criterion 1: queued at the cap, once                                         #
# --------------------------------------------------------------------------- #


def test_a_labelled_issue_at_the_cap_is_queued_once(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    tracker: FakeTracker,
    enqueued: list[AgentObjective],
) -> None:
    connection_id = _connection(factory, project_id)
    tracker.add("1")
    tracker.add("2", labels=("forge:run", "priority:3"))
    assert _label(factory, connections, connection_id, "1")["dispatch_action"] == "dispatched"

    second = _label(factory, connections, connection_id, "2", delivery_id="gh-2")

    assert second["dispatch_action"] == "queued"
    assert second["dispatch_reason"] == "max_active_runs_reached"
    assert len(enqueued) == 1
    [entry] = _entries(factory)
    assert (entry.connection_id, entry.external_id, entry.priority, entry.delivery_id) == (
        connection_id,
        "2",
        3,
        "gh-2",
    )
    assert entry.labelled_at.replace(tzinfo=UTC) == T0
    assert _base._delivery(factory, _delivery_row(factory, "gh-2")).error is None

    # A redelivery of the same delivery (the standalone re-drive) stores nothing new.
    connection = connections.get_connection_any_workspace(connection_id)
    assert connection is not None
    again = maybe_dispatch(
        factory,
        connection=connection,
        delivery=_base._delivery(factory, _delivery_row(factory, "gh-2")),
        payload=_base._payload(),
        connections=connections,
    )
    assert again.action == "queued"
    assert len(_entries(factory)) == 1
    assert len(enqueued) == 1


def _delivery_row(factory: sessionmaker[Session], delivery_id: str) -> uuid.UUID:
    with factory() as session:
        row_id = session.scalar(
            select(_base.PMWebhookDelivery.id).where(
                _base.PMWebhookDelivery.delivery_id == delivery_id
            )
        )
    assert row_id is not None
    return row_id


# --------------------------------------------------------------------------- #
# Criterion 2: priority, then labelled time                                    #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("prefix", ["priority:", "P-"])
def test_queue_orders_by_priority_label_then_labelled_time(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    tracker: FakeTracker,
    enqueued: list[AgentObjective],
    prefix: str,
) -> None:
    config: dict[str, Any] = {} if prefix == "priority:" else {"priority_label_prefix": prefix}
    connection_id = _connection(factory, project_id, **config)
    tracker.add("1")
    tracker.add("10")  # unprioritised, labelled first
    tracker.add("11", labels=("forge:run", f"{prefix}2"))
    tracker.add("12", labels=("forge:run", f"{prefix}1"))
    tracker.add("13", labels=("forge:run", f"{prefix}1"))  # same priority, labelled later
    _label(factory, connections, connection_id, "1")
    for minutes, number in enumerate(["10", "11", "13", "12"]):
        at = T0 + timedelta(minutes=minutes) if number != "12" else T0 + timedelta(seconds=30)
        assert _label(factory, connections, connection_id, number, at=at)["dispatch_action"] == (
            "queued"
        )

    assert [number for number, _ in _queue(connections, connection_id)] == ["12", "13", "11", "10"]

    # The worker picks in the same order.
    _finish_runs(factory)
    outcome = start_next_queued(factory, connection_id=connection_id, connections=connections)
    assert outcome.action == "dispatched"
    assert _issue_of(enqueued[-1]) == "12"


def test_a_label_without_a_number_is_unprioritised() -> None:
    assert pm_dispatch_module._priority(["priority:high", "bug"], "priority:") is None
    assert pm_dispatch_module._priority(["Priority: 4", "priority:2"], "priority:") == 2


# --------------------------------------------------------------------------- #
# Criterion 3: dependencies read from the tracker at selection time            #
# --------------------------------------------------------------------------- #


def test_an_issue_waits_while_a_dependency_is_open(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    tracker: FakeTracker,
    enqueued: list[AgentObjective],
) -> None:
    connection_id = _connection(factory, project_id)
    tracker.add("1")
    tracker.add("9", labels=())  # the dependency, open
    tracker.add("8", labels=(), closed=True)
    tracker.add("2", labels=("forge:run", "priority:1"), body="Work.\n\n- Depends on: #8, #9\n")
    tracker.add("3", labels=("forge:run", "priority:2"))
    run_1 = _label(factory, connections, connection_id, "1")["run_id"]
    _label(factory, connections, connection_id, "2")
    _label(factory, connections, connection_id, "3")

    _free_slot(factory, connections, run_1)

    # #2 comes first but waits on #9; #3 starts in its place.
    assert [_issue_of(o) for o in enqueued] == ["1", "3"]
    assert _queue(connections, connection_id) == [("2", "dependency #9 open")]

    # Closing #9 after #2 was queued counts: state is read when a slot frees.
    tracker.close("9")
    run_3 = str(enqueued[-1].context["agent_run_id"])
    _free_slot(factory, connections, run_3)
    assert [_issue_of(o) for o in enqueued] == ["1", "3", "2"]
    assert _queue(connections, connection_id) == []


def test_an_issue_with_an_open_dependency_waits_below_the_cap_too(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    tracker: FakeTracker,
    enqueued: list[AgentObjective],
) -> None:
    connection_id = _connection(factory, project_id)
    tracker.add("9", labels=())
    tracker.add("2", body="Depends on: #9")

    result = _label(factory, connections, connection_id, "2")

    assert (result["dispatch_action"], result["dispatch_reason"]) == (
        "queued",
        "dependency #9 open",
    )
    assert enqueued == []


def test_a_dependency_the_tracker_cannot_find_counts_as_open(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    tracker: FakeTracker,
    enqueued: list[AgentObjective],
) -> None:
    connection_id = _connection(factory, project_id)
    tracker.add("1")
    tracker.add("2", body="Depends on: #404")
    run_1 = _label(factory, connections, connection_id, "1")["run_id"]
    _label(factory, connections, connection_id, "2")

    _free_slot(factory, connections, run_1)

    assert [_issue_of(o) for o in enqueued] == ["1"]
    assert _queue(connections, connection_id) == [("2", "dependency #404 open")]


# --------------------------------------------------------------------------- #
# Criterion 4: a run that ends starts at most one entry, through the guards    #
# --------------------------------------------------------------------------- #


def test_a_finished_run_starts_one_queued_issue(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    tracker: FakeTracker,
    enqueued: list[AgentObjective],
) -> None:
    connection_id = _connection(factory, project_id)
    for number in ("1", "2", "3"):
        tracker.add(number)
    run_1 = _label(factory, connections, connection_id, "1")["run_id"]
    _label(factory, connections, connection_id, "2", at=T0)
    _label(factory, connections, connection_id, "3", at=T0 + timedelta(minutes=1))

    _free_slot(factory, connections, run_1)

    assert [_issue_of(o) for o in enqueued] == ["1", "2"]
    assert _queue(connections, connection_id) == [("3", "max_active_runs_reached")]
    # The started run carries the queued delivery, so it can never start again.
    started = enqueued[-1].context["tracker"]
    assert started["delivery_id"] == f"gh-2-{T0.timestamp()}"
    # A redelivered outcome for the same run starts nothing more.
    _free_slot(factory, connections, run_1)
    assert len(enqueued) == 2


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("close", "issue_closed"),
        ("unlabel", "label_removed"),
        ("disallow_sender", "sender_not_allowed"),
    ],
)
def test_a_queued_issue_no_longer_eligible_is_dropped_with_why(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    tracker: FakeTracker,
    enqueued: list[AgentObjective],
    change: str,
    reason: str,
) -> None:
    connection_id = _connection(factory, project_id)
    for number in ("1", "2", "3"):
        tracker.add(number)
    run_1 = _label(factory, connections, connection_id, "1")["run_id"]
    _label(factory, connections, connection_id, "2", at=T0)
    _label(factory, connections, connection_id, "3", at=T0 + timedelta(minutes=1))
    if change == "close":
        tracker.close("2")
    elif change == "unlabel":
        tracker.add("2", labels=("bug",))
    else:
        with factory() as session:
            connection = session.get(PMConnection, connection_id)
            assert connection is not None
            connection.config = {"dispatch": _base._dispatch_config(allowed_senders=["hubot"])}
            session.commit()

    _free_slot(factory, connections, run_1)

    dropped = [(e.external_id, e.reason) for e in _entries(factory, dropped=True)]
    if change == "disallow_sender":
        # #3 was labelled by the same sender: it is refused for the same reason.
        assert dropped == [("2", reason), ("3", reason)]
        assert [_issue_of(o) for o in enqueued] == ["1"]
    else:
        assert dropped == [("2", reason)]
        assert [_issue_of(o) for o in enqueued] == ["1", "3"]


def test_a_governed_run_that_ends_frees_its_slot(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    project_id: uuid.UUID,
    tracker: FakeTracker,
    temporal: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both engines queue and free slots the same way."""
    monkeypatch.setattr(pm_dispatch_module, "_connection_service", lambda _factory: connections)
    connection_id = _connection(factory, project_id)
    tracker.add("1")
    tracker.add("2")
    first = _label(factory, connections, connection_id, "1")
    assert first["dispatch_action"] == "dispatched"
    assert _label(factory, connections, connection_id, "2")["dispatch_action"] == "queued"
    assert len(temporal.started) == 1

    _base._reach(factory, uuid.UUID(first["run_id"]), "failed")

    assert len(temporal.started) == 2
    assert _queue(connections, connection_id) == []
