"""The Prometheus scrape port each service opens for the compose network (#661)."""

from __future__ import annotations

import socket
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import replace

import pytest

from scf_obs.metrics import RecordingMetrics, reset_metrics
from scf_obs.scrape import start_scrape_server
from scf_obs.settings import ObsSettings
from scf_obs.telemetry import setup_telemetry, shutdown_telemetry


@pytest.fixture(autouse=True)
def _isolate() -> Iterator[None]:
    yield
    shutdown_telemetry()
    reset_metrics()


@pytest.fixture
def port() -> int:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        return int(free.getsockname()[1])


def _get(port: int, path: str = "/metrics") -> tuple[int, str, str]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
            return response.status, response.headers["Content-Type"], response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, "", ""


def test_a_service_serves_its_metrics_on_the_port(port: int) -> None:
    handle = setup_telemetry("svc", ObsSettings(enabled=True, metrics_port=port))
    assert isinstance(handle.metrics, RecordingMetrics)
    handle.metrics.record_mcp_call(connection='a"b\\c\nd', status="ok", latency_seconds=0.5)

    status, content_type, body = _get(port)

    assert status == 200 and content_type == "text/plain; version=0.0.4"
    # A value that closed its own quotes would fail the whole scrape.
    assert r'connection="a\"b\\c\nd",status="ok"} 1' in body
    assert _get(port, "/")[0] == _get(port, "/health")[0] == 404


def test_the_target_is_up_with_observability_off(port: int) -> None:
    setup_telemetry("svc", ObsSettings(enabled=False, metrics_port=port))
    assert _get(port)[::2] == (200, "")


def test_no_port_is_opened_unless_one_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    assert setup_telemetry("svc", ObsSettings(enabled=True)).scrape is None
    for raw, expected in ((None, None), ("", None), ("off", None), ("9100", 9100)):
        if raw is None:
            monkeypatch.delenv("SCF_METRICS_PORT", raising=False)
        else:
            monkeypatch.setenv("SCF_METRICS_PORT", raw)
        assert ObsSettings.from_env("svc").metrics_port == expected


def test_shutdown_frees_the_port_and_a_taken_one_is_not_fatal(port: int) -> None:
    settings = ObsSettings(enabled=True, metrics_port=port)
    assert setup_telemetry("svc", settings).scrape is not None
    assert start_scrape_server(port) is None  # another process of the same container
    # Reconfiguring closes the old port before it opens the new one.
    assert setup_telemetry("svc", replace(settings, environment="other")).scrape is not None
    shutdown_telemetry()
    with pytest.raises(urllib.error.URLError):
        _get(port)
