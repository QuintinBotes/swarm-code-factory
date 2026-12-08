"""#380: no tracker event is lost silently.

* The dispatch hint is read from the delivery row, not from task arguments.
* A periodic sweep re-enqueues deliveries left ``received``, oldest first,
  with a cap; a claimed row is never processed twice.
* A periodic poll syncs items changed since each board's cursor, advancing the
  cursor only once the walk is stored; it records trigger labels nothing
  answered as missed triggers and never starts a run; a rate limit blocks only
  that connection until its ``Retry-After`` has passed.

Hermetic: in-memory SQLite, fake adapters through the ``build_adapter`` seam.
The concurrent claim runs against Postgres in ``test_pm_claim_postgres.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import StaticPool, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.auth.crypto import HmacAeadCipher
from scf_api.auth.vault import SecretVault
from scf_api.observability.audit import AuditLog
from scf_api.services import pm_service as pm_service_module
from scf_api.services.pm_service import PMConnectionService
from scf_contracts.enums import Direction
from scf_contracts.pm import ExternalTask, PMConnectionConfig, PMProvider, StatusCategory
from scf_db.base import Base
from scf_db.models import AgentRun, Project, Task, Workspace
from scf_db.models.enums import PMDeliveryStatus
from scf_db.models.enums import PMProvider as DbPMProvider
from scf_db.models.pm import PMConnection, PMWebhookDelivery
from scf_integrations.pm.errors import ProviderError, RateLimitError
from scf_worker.tasks.pm_sync import (
    poll_connections,
    process_webhook,
    reprocess_stuck_deliveries,
)

WS_ID = uuid.uuid4()
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


class FakeAdapter:
    """A board the poll walks: pages of items, or a fault on a given page."""

    provider = PMProvider.linear
    supports_changed_since = True

    def __init__(self) -> None:
        self.pages: list[list[ExternalTask]] = []
        self.raise_on_page: dict[int, Exception] = {}
        self.list_calls: list[dict[str, Any]] = []
        self.fetch_calls: list[str] = []

    def map_status(self, value: str, direction: Direction) -> str:
        return StatusCategory.started.value

    def map_priority(self, value: str, direction: Direction) -> str:
        return value

    def map_fields(self, fields: dict, direction: Direction) -> dict:
        return dict(fields)

    async def fetch_external(self, external_id: str) -> ExternalTask:
        self.fetch_calls.append(external_id)
        raise AssertionError("this test never fetches")

    async def list_external(
        self, *, cursor: str | None = None, limit: int = 50, updated_since: datetime | None = None
    ) -> tuple[list[ExternalTask], str | None]:
        index = int(cursor or 0)
        self.list_calls.append({"cursor": cursor, "updated_since": updated_since})
        if index in self.raise_on_page:
            raise self.raise_on_page[index]
        page = self.pages[index] if index < len(self.pages) else []
        return page, str(index + 1) if index + 1 < len(self.pages) else None


class Boards:
    """One fake adapter per connection, picked by the context's connection id."""

    def __init__(self) -> None:
        self.by_connection: dict[uuid.UUID, FakeAdapter] = {}

    def __call__(self, connection_id: uuid.UUID) -> FakeAdapter:
        return self.by_connection.setdefault(connection_id, FakeAdapter())


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


@pytest.fixture
def boards(monkeypatch: pytest.MonkeyPatch) -> Boards:
    boards = Boards()

    def _build(provider: object, transport: object, ctx: Any, *, auth_header: Any = None) -> Any:
        return boards(ctx.connection_id)

    monkeypatch.setattr("scf_integrations.pm.registry.build_adapter", _build)
    monkeypatch.setattr(pm_service_module, "build_adapter", _build)
    return boards


@pytest.fixture
def connections(factory: sessionmaker[Session]) -> PMConnectionService:
    with factory() as session:
        session.add(Workspace(id=WS_ID, name="Acme", slug="acme"))
        session.commit()
    return PMConnectionService(
        session_factory=factory,
        vault=SecretVault(cipher=HmacAeadCipher(b"0" * 32)),
        audit=AuditLog(),
        transport_factory=lambda connection: object(),  # type: ignore[arg-type,return-value]
    )


def _connection(
    factory: sessionmaker[Session],
    connections: PMConnectionService,
    *,
    key: str = "ENG",
    dispatch: dict | None = None,
    created_at: datetime = NOW - timedelta(days=1),
) -> uuid.UUID:
    with factory() as session:
        project = Project(workspace_id=WS_ID, name=f"P-{key}", key=key)
        session.add(project)
        session.commit()
        project_id = project.id
    conn = connections.create(
        WS_ID,
        PMConnectionConfig(
            provider=PMProvider.linear,
            name=key,
            project_id=project_id,
            external_project_key=key,
            auth_type="api_token",
            api_token="tok",
            dispatch=dispatch or {},
        ),
    )
    with factory() as session:
        row = session.get(PMConnection, conn.id)
        assert row is not None
        row.created_at = created_at
        session.commit()
    return conn.id


def _item(external_id: str, *, minute: int, labels: list[str] | None = None) -> ExternalTask:
    return ExternalTask(
        provider=PMProvider.linear,
        external_id=external_id,
        external_key=f"ENG-{external_id}",
        url=f"https://linear.app/acme/issue/ENG-{external_id}",
        title=f"Item {external_id}",
        status_name="In Progress",
        status_category=StatusCategory.started,
        labels=labels or [],
        external_updated_at=NOW - timedelta(hours=1) + timedelta(minutes=minute),
    )


def _delivery(
    factory: sessionmaker[Session],
    connection_id: uuid.UUID,
    *,
    received_at: datetime = NOW,
    status: PMDeliveryStatus = PMDeliveryStatus.RECEIVED,
    hint: dict | None = None,
    external_id: str = "ext-1",
    claimed_at: datetime | None = None,
) -> uuid.UUID:
    with factory() as session:
        row = PMWebhookDelivery(
            provider=DbPMProvider.LINEAR,
            connection_id=connection_id,
            delivery_id=f"wh-{uuid.uuid4()}",
            event_type="issue.updated",
            external_id=external_id,
            payload_hash=uuid.uuid4().hex,
            signature_valid=True,
            received_at=received_at,
            status=status,
            hint=hint,
            claimed_at=claimed_at,
        )
        session.add(row)
        session.commit()
        return row.id


def _conn_row(factory: sessionmaker[Session], connection_id: uuid.UUID) -> PMConnection:
    with factory() as session:
        row = session.get(PMConnection, connection_id)
        assert row is not None
        session.expunge(row)
        return row


def _aware(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


# --------------------------------------------------------------------------- #
# AC1: the hint lives on the row                                              #
# --------------------------------------------------------------------------- #


def test_processing_reads_the_hint_from_the_row_not_the_task_arguments(
    factory: sessionmaker[Session], connections: PMConnectionService, boards: Boards
) -> None:
    conn_id = _connection(factory, connections)
    # An echo of SCF's own comment is known only from the hint: with no task
    # argument, a row-stored hint still suppresses the board write.
    row_id = _delivery(factory, conn_id, hint={"forge_run_marker": str(uuid.uuid4())})

    result = process_webhook(factory, row_id, connections=connections, payload=None)

    assert result["action"] == "skipped_echo"
    assert boards(conn_id).fetch_calls == []


# --------------------------------------------------------------------------- #
# AC2: reprocess sweep + claim                                                #
# --------------------------------------------------------------------------- #


def test_sweep_reenqueues_old_received_deliveries_oldest_first_with_a_cap(
    factory: sessionmaker[Session], connections: PMConnectionService
) -> None:
    conn_id = _connection(factory, connections)
    oldest = _delivery(factory, conn_id, received_at=NOW - timedelta(hours=3))
    middle = _delivery(factory, conn_id, received_at=NOW - timedelta(hours=2))
    _delivery(factory, conn_id, received_at=NOW - timedelta(hours=1))  # past the cap
    _delivery(factory, conn_id, received_at=NOW - timedelta(seconds=30))  # too young
    _delivery(
        factory,
        conn_id,
        received_at=NOW - timedelta(hours=4),
        status=PMDeliveryStatus.PROCESSED,
    )
    enqueued: list[uuid.UUID] = []

    result = reprocess_stuck_deliveries(
        factory, enqueue=enqueued.append, older_than_s=300, limit=2, now=NOW
    )

    assert result == enqueued == [oldest, middle]


def test_sweep_reenqueues_a_row_whose_claim_went_stale(
    factory: sessionmaker[Session], connections: PMConnectionService
) -> None:
    conn_id = _connection(factory, connections)
    stale = _delivery(
        factory,
        conn_id,
        received_at=NOW - timedelta(hours=2),
        status=PMDeliveryStatus.PROCESSING,
        claimed_at=NOW - timedelta(hours=2),
    )
    _delivery(  # a worker holds this one right now
        factory,
        conn_id,
        received_at=NOW - timedelta(hours=1),
        status=PMDeliveryStatus.PROCESSING,
        claimed_at=NOW - timedelta(seconds=10),
    )
    enqueued: list[uuid.UUID] = []

    reprocess_stuck_deliveries(
        factory, enqueue=enqueued.append, older_than_s=300, limit=10, now=NOW
    )

    assert enqueued == [stale]


def test_a_claimed_delivery_is_not_processed_by_a_second_worker(
    factory: sessionmaker[Session], connections: PMConnectionService, boards: Boards
) -> None:
    conn_id = _connection(factory, connections)
    row_id = _delivery(
        factory, conn_id, status=PMDeliveryStatus.PROCESSING, claimed_at=datetime.now(UTC)
    )

    result = process_webhook(factory, row_id, connections=connections)

    assert result["action"] == "already_claimed"
    assert boards(conn_id).fetch_calls == []


# --------------------------------------------------------------------------- #
# AC4: poll + cursor                                                          #
# --------------------------------------------------------------------------- #


def test_poll_syncs_changed_items_and_advances_the_cursor_after_storing(
    factory: sessionmaker[Session], connections: PMConnectionService, boards: Boards
) -> None:
    conn_id = _connection(factory, connections)
    board = boards(conn_id)
    board.pages = [[_item("a", minute=1), _item("b", minute=5)], [_item("c", minute=3)]]

    assert poll_connections(factory, connections=connections, now=NOW) == {str(conn_id): "polled"}

    row = _conn_row(factory, conn_id)
    assert _aware(row.poll_cursor_at) == NOW - timedelta(hours=1) + timedelta(minutes=5)
    assert _aware(row.last_polled_at) == NOW
    # The first poll starts from the connection's creation.
    assert board.list_calls[0]["updated_since"] == NOW - timedelta(days=1)
    with factory() as session:
        assert sorted(t.title for t in session.scalars(select(Task))) == [
            "Item a",
            "Item b",
            "Item c",
        ]

    board.pages = [[]]
    poll_connections(factory, connections=connections, now=NOW + timedelta(minutes=15))
    assert board.list_calls[-1]["updated_since"] == NOW - timedelta(hours=1) + timedelta(minutes=5)


def test_a_walk_that_fails_part_way_keeps_the_cursor(
    factory: sessionmaker[Session], connections: PMConnectionService, boards: Boards
) -> None:
    conn_id = _connection(factory, connections)
    board = boards(conn_id)
    board.pages = [[_item("a", minute=1)], [_item("b", minute=2)]]
    board.raise_on_page = {1: ProviderError("upstream 502", status_code=502)}

    assert poll_connections(factory, connections=connections, now=NOW) == {str(conn_id): "error"}

    row = _conn_row(factory, conn_id)
    assert row.poll_cursor_at is None
    assert row.last_polled_at is None


def test_a_board_whose_adapter_cannot_list_changes_is_not_polled(
    factory: sessionmaker[Session], connections: PMConnectionService, boards: Boards
) -> None:
    conn_id = _connection(factory, connections)
    boards(conn_id).supports_changed_since = False  # type: ignore[misc]

    assert poll_connections(factory, connections=connections, now=NOW) == {
        str(conn_id): "unsupported"
    }
    assert boards(conn_id).list_calls == []


# --------------------------------------------------------------------------- #
# AC5: missed triggers, never a run                                           #
# --------------------------------------------------------------------------- #


def test_poll_records_trigger_labels_nothing_answered_and_starts_no_run(
    factory: sessionmaker[Session], connections: PMConnectionService, boards: Boards
) -> None:
    conn_id = _connection(
        factory,
        connections,
        dispatch={
            "enabled": True,
            "label": "forge:run",
            "allowed_senders": ["0b5c7e3a-1f2d-4c6b-9a8e-123456789abc"],
        },
    )
    _delivery(factory, conn_id, external_id="delivered", hint={"label": "forge:run"})
    with factory() as session:
        session.add(
            AgentRun(
                workspace_id=WS_ID,
                inputs={
                    "context": {"tracker": {"connection_id": str(conn_id), "external_id": "ran"}}
                },
            )
        )
        session.commit()
    boards(conn_id).pages = [
        [
            _item("missed", minute=1, labels=["forge:run"]),
            _item("delivered", minute=2, labels=["forge:run"]),
            _item("ran", minute=3, labels=["forge:run"]),
            _item("plain", minute=4, labels=["backend"]),
        ]
    ]

    poll_connections(factory, connections=connections, now=NOW)
    poll_connections(factory, connections=connections, now=NOW + timedelta(minutes=15))

    missed = _conn_row(factory, conn_id).missed_triggers or []
    assert [m["external_id"] for m in missed] == ["missed"]  # once, not per poll
    assert missed[0]["label"] == "forge:run"
    with factory() as session:
        assert len(session.scalars(select(AgentRun)).all()) == 1  # only the seeded one


def test_no_missed_triggers_while_dispatch_is_off(
    factory: sessionmaker[Session], connections: PMConnectionService, boards: Boards
) -> None:
    conn_id = _connection(factory, connections)
    boards(conn_id).pages = [[_item("x", minute=1, labels=["forge:run"])]]

    poll_connections(factory, connections=connections, now=NOW)

    assert not _conn_row(factory, conn_id).missed_triggers


# --------------------------------------------------------------------------- #
# AC7: rate limits                                                            #
# --------------------------------------------------------------------------- #


def test_a_rate_limit_blocks_only_that_connection_until_retry_after(
    factory: sessionmaker[Session], connections: PMConnectionService, boards: Boards
) -> None:
    limited = _connection(factory, connections, key="LIM")
    other = _connection(factory, connections, key="OTH")
    boards(limited).raise_on_page = {0: RateLimitError("slow down", retry_after=120)}
    boards(other).pages = [[_item("o", minute=1)]]

    first = poll_connections(factory, connections=connections, now=NOW)

    assert first == {str(limited): "rate_limited", str(other): "polled"}
    assert _aware(_conn_row(factory, limited).poll_blocked_until) == NOW + timedelta(seconds=120)

    calls = len(boards(limited).list_calls)
    early = poll_connections(factory, connections=connections, now=NOW + timedelta(seconds=60))
    assert early[str(limited)] == "rate_limited"
    assert len(boards(limited).list_calls) == calls  # not asked while blocked

    boards(limited).raise_on_page = {}
    later = poll_connections(factory, connections=connections, now=NOW + timedelta(seconds=121))
    assert later[str(limited)] == "polled"
    assert _conn_row(factory, limited).poll_blocked_until is None
