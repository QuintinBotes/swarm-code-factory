"""#380 at the API: the delivery row keeps its hint, and connection health shows.

* An accepted webhook stores its parsed hint on the delivery row, so a row
  whose enqueue failed can be reprocessed with everything dispatch needs.
* The connection detail shows when the last webhook arrived and when the
  board was last polled, marks a connection with no webhook within its window
  degraded, and lists missed triggers.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from scf_db.models.enums import PMDeliveryStatus
from scf_db.models.pm import PMConnection, PMWebhookDelivery

from .test_webhooks import _create, _signed_linear


def _backdate(session_factory, connection_id: str, *, hours: int) -> None:
    with session_factory() as session:
        row = session.get(PMConnection, uuid.UUID(connection_id))
        row.created_at = datetime.now(UTC) - timedelta(hours=hours)
        session.commit()


def test_a_delivery_whose_enqueue_failed_keeps_its_hint_and_stable_id(
    client, project_id, pm_service, vault, session_factory, monkeypatch
) -> None:
    conn = _create(client, project_id, "linear")
    body, headers = _signed_linear(pm_service, vault, conn, webhook_id="wh-h-1")

    def _boom(_row_id: uuid.UUID, _payload: dict | None = None) -> None:
        raise RuntimeError("broker down")

    monkeypatch.setattr(pm_service, "_enqueue_process_webhook", _boom)
    resp = client.post(
        f"/integrations/pm/webhooks/linear/{conn['id']}",
        content=body,
        headers={**headers, "Linear-Delivery": "delivery-42"},
    )
    assert resp.status_code == 202

    with session_factory() as session:
        row = session.query(PMWebhookDelivery).one()
    assert row.status == PMDeliveryStatus.RECEIVED  # left for the reprocess sweep
    assert row.hint == {
        "action": "update",
        "type": "Issue",
        "identifier": "ENG-1",
        "trigger": None,
        "forge_run_marker": None,
    }
    assert row.delivery_id == "linear:delivery-42"


def test_detail_shows_last_webhook_and_last_poll(
    client, project_id, pm_service, vault, session_factory
) -> None:
    conn = _create(client, project_id, "linear")
    detail = client.get(f"/integrations/pm/connections/{conn['id']}").json()
    assert detail["last_webhook_at"] is None
    assert detail["last_polled_at"] is None
    assert detail["webhook_degraded"] is False  # just created, inside its window
    assert detail["webhook_window_minutes"] == 24 * 60

    body, headers = _signed_linear(pm_service, vault, conn, webhook_id="wh-h-2")
    client.post(f"/integrations/pm/webhooks/linear/{conn['id']}", content=body, headers=headers)
    polled = datetime(2026, 12, 2, 9, 30, tzinfo=UTC)
    with session_factory() as session:
        row = session.get(PMConnection, uuid.UUID(conn["id"]))
        row.last_polled_at = polled
        row.missed_triggers = [{"external_id": "uuid-9", "label": "forge:run"}]
        session.commit()

    detail = client.get(f"/integrations/pm/connections/{conn['id']}").json()
    assert detail["last_webhook_at"] is not None
    assert datetime.fromisoformat(detail["last_polled_at"]).replace(tzinfo=UTC) == polled
    assert detail["missed_triggers"] == [{"external_id": "uuid-9", "label": "forge:run"}]


def test_a_connection_with_no_webhook_in_its_window_is_degraded(
    client, project_id, session_factory
) -> None:
    conn = _create(client, project_id, "linear")
    _backdate(session_factory, conn["id"], hours=30)
    url = f"/integrations/pm/connections/{conn['id']}"

    assert client.get(url).json()["webhook_degraded"] is True

    patched = client.patch(url, json={"webhook_window_minutes": 48 * 60})
    assert patched.status_code == 200
    detail = client.get(url).json()
    assert detail["webhook_window_minutes"] == 48 * 60
    assert detail["webhook_degraded"] is False

    # A disabled connection expects no webhooks.
    client.patch(url, json={"webhook_window_minutes": 60, "enabled": False})
    assert client.get(url).json()["webhook_degraded"] is False


def test_webhook_window_is_bounded(client, project_id) -> None:
    conn = _create(client, project_id, "linear")
    resp = client.patch(
        f"/integrations/pm/connections/{conn['id']}", json={"webhook_window_minutes": 1}
    )
    assert resp.status_code == 422
