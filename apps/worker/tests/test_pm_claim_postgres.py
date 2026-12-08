"""Postgres race coverage for the delivery claim (#380).

Two workers that pick the same ``received`` delivery at once must not both
process it: the claim is one compare-and-set ``UPDATE`` on the row's status,
so exactly one wins and the other finds the row claimed. Skips cleanly without
``FORGE_TEST_DATABASE_URL`` (see the root ``conftest.py`` ``pg_engine`` fixture).
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session, sessionmaker

from scf_db.base import Base
from scf_db.models import Project, Workspace
from scf_db.models.enums import (
    PMAuthType,
    PMConflictPolicy,
    PMConnectionStatus,
    PMDeliveryStatus,
    PMProvider,
    PMSyncDirection,
)
from scf_db.models.pm import PMConnection, PMWebhookDelivery
from scf_worker.tasks.pm_sync import _claim

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("pg_engine")]


@pytest.fixture
def factory(pg_engine) -> Iterator[sessionmaker[Session]]:
    Base.metadata.create_all(pg_engine)
    try:
        yield sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)
    finally:
        Base.metadata.drop_all(pg_engine)


def _seed(factory: sessionmaker[Session]) -> uuid.UUID:
    ws = uuid.uuid4()
    with factory() as session:
        session.add(Workspace(id=ws, name="Acme", slug=f"acme-{ws.hex[:8]}"))
        session.flush()
        project = Project(workspace_id=ws, name="Core", key="CORE")
        session.add(project)
        session.flush()
        conn = PMConnection(
            workspace_id=ws,
            provider=PMProvider.LINEAR,
            name="Linear",
            project_id=project.id,
            external_project_key="ENG",
            external_project_id="ENG",
            auth_type=PMAuthType.API_TOKEN,
            sync_direction=PMSyncDirection.BIDIRECTIONAL,
            conflict_policy=PMConflictPolicy.EXTERNAL_WINS,
            status=PMConnectionStatus.CONNECTED,
        )
        session.add(conn)
        session.flush()
        row = PMWebhookDelivery(
            provider=PMProvider.LINEAR,
            connection_id=conn.id,
            delivery_id=f"wh-{uuid.uuid4()}",
            event_type="issue.updated",
            external_id="ext-1",
            payload_hash="h",
            signature_valid=True,
            received_at=datetime.now(UTC),
            status=PMDeliveryStatus.RECEIVED,
        )
        session.add(row)
        session.commit()
        return row.id


def test_two_workers_claiming_one_delivery_only_one_wins(
    factory: sessionmaker[Session],
) -> None:
    row_id = _seed(factory)
    start = threading.Barrier(8)
    wins: list[bool] = []
    lock = threading.Lock()

    def worker() -> None:
        start.wait()
        won = _claim(factory, row_id)
        with lock:
            wins.append(won)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(wins) == [False] * 7 + [True]
    with factory() as session:
        row = session.get(PMWebhookDelivery, row_id)
        assert row is not None
        assert row.status == PMDeliveryStatus.PROCESSING
        assert row.claimed_at is not None
