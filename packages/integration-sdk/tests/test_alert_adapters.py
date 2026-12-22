"""Alert adapter verify/normalize tests over recorded fixtures (F17, AC4)."""

from __future__ import annotations

from pathlib import Path

import pytest

from scf_contracts.enums import IncidentSeverity
from scf_contracts.incident import AlertProvider
from scf_integrations.alerts import (
    DatadogAlertAdapter,
    GrafanaAlertAdapter,
    PagerDutyAlertAdapter,
    SentryAlertAdapter,
    get_alert_adapter,
)

FIXTURES = Path(__file__).parent / "fixtures" / "alerts"

CASES = [
    (PagerDutyAlertAdapter(), "pagerduty.json", IncidentSeverity.CRITICAL, "checkout-api:5xx"),
    (DatadogAlertAdapter(), "datadog.json", IncidentSeverity.CRITICAL, "checkout-api:latency"),
    (SentryAlertAdapter(), "sentry.json", IncidentSeverity.HIGH, "ISSUE-42"),
    (GrafanaAlertAdapter(), "grafana.json", IncidentSeverity.CRITICAL, "abc123fingerprint"),
]


@pytest.mark.parametrize(("adapter", "fixture", "severity", "dedup"), CASES)
def test_normalize_from_fixture(adapter, fixture: str, severity, dedup: str) -> None:
    body = (FIXTURES / fixture).read_bytes()
    alert = adapter.normalize(body=body, headers={})
    assert alert.provider is adapter.provider
    assert alert.severity is severity
    assert alert.dedup_key == dedup
    assert alert.title


@pytest.mark.parametrize(("adapter", "fixture", "severity", "dedup"), CASES)
def test_verify_good_bad_and_missing_signature(adapter, fixture: str, severity, dedup: str) -> None:
    body = (FIXTURES / fixture).read_bytes()
    secret = "shh-secret"
    good = adapter.sign(secret, body)
    header_name = adapter.signature_header
    # Good signature.
    assert adapter.verify(secret=secret, body=body, headers={header_name: good}) is True
    # Bad signature.
    assert (
        adapter.verify(
            secret=secret, body=body, headers={header_name: adapter.signature_prefix + "deadbeef"}
        )
        is False
    )
    # Missing signature.
    assert adapter.verify(secret=secret, body=body, headers={}) is False
    # Empty secret -> fail closed.
    assert adapter.verify(secret="", body=body, headers={header_name: good}) is False
    # Tampered body invalidates an otherwise-good signature.
    assert adapter.verify(secret=secret, body=body + b" ", headers={header_name: good}) is False


def test_alertmanager_verifies_a_bearer_token() -> None:
    adapter = get_alert_adapter("alertmanager")
    for value, accepted in (("Bearer s3cret", True), ("Bearer other", False), ("s3cret", False)):
        headers = {"authorization": value}
        assert adapter.verify(secret="s3cret", body=b"{}", headers=headers) is accepted
    assert adapter.verify(secret="s3cret", body=b"{}", headers={}) is False
    assert adapter.verify(secret="", body=b"{}", headers={"authorization": "Bearer "}) is False


def test_registry_lookup() -> None:
    assert isinstance(get_alert_adapter(AlertProvider.SENTRY), SentryAlertAdapter)
    assert isinstance(get_alert_adapter("datadog"), DatadogAlertAdapter)
    with pytest.raises(KeyError):
        get_alert_adapter(AlertProvider.MANUAL)


def test_a_resolved_alert_says_so() -> None:
    # #901: a resolved alert opened a new incident; a mixed group was named after either.
    import json

    def body(path: str, **changes: object) -> bytes:
        return json.dumps({**json.loads((FIXTURES / path).read_bytes()), **changes}).encode()

    firing = {"status": "firing", "fingerprint": "still", "labels": {"alertname": "Firing"}}
    done = {"status": "resolved", "fingerprint": "done", "labels": {"alertname": "Done"}}
    grafana = GrafanaAlertAdapter()
    mixed = grafana.normalize(body=body("grafana.json", alerts=[done, firing]), headers={})
    assert (mixed.resolved, mixed.dedup_key) == (False, "still")
    over = grafana.normalize(
        body=body("grafana.json", status="resolved", alerts=[done]), headers={}
    )
    assert over.resolved

    pd = json.loads((FIXTURES / "pagerduty.json").read_bytes())
    pd["event"]["event_type"] = "incident.resolved"
    assert PagerDutyAlertAdapter().normalize(body=json.dumps(pd).encode(), headers={}).resolved
    assert (
        SentryAlertAdapter()
        .normalize(body=body("sentry.json", action="resolved"), headers={})
        .resolved
    )
    for adapter, fixture, *_ in CASES:
        assert not adapter.normalize(body=(FIXTURES / fixture).read_bytes(), headers={}).resolved
