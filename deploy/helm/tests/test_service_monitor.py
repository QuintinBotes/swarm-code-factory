"""The chart's ServiceMonitor scrapes what the services serve (#791)."""

from __future__ import annotations

import subprocess
import urllib.request
from typing import Any

import yaml
from helm_chart_lib import CHART_DIR, RUN_STORAGE, require_helm

from scf_obs.scrape import start_scrape_server
from scf_obs.settings import ObsSettings

SCRAPED = {"api", "mcp-gateway"}


def _render(*args: str) -> list[dict[str, Any]]:
    command = [require_helm(), "template", "scf", str(CHART_DIR), *RUN_STORAGE, *args]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def _component(doc: dict[str, Any]) -> str | None:
    return (doc["metadata"].get("labels") or {}).get("app.kubernetes.io/component")


def _ours(docs: list[dict[str, Any]], kind: str) -> dict[str | None, dict[str, Any]]:
    return {_component(d): d for d in docs if d["kind"] == kind}


def test_every_scraped_service_serves_the_port_and_path(monkeypatch) -> None:
    docs = _render("--set", "metrics.serviceMonitor.enabled=true")
    [monitor] = _ours(docs, "ServiceMonitor").values()
    [endpoint] = monitor["spec"]["endpoints"]
    ports = {
        name: port
        for name, service in _ours(docs, "Service").items()
        if monitor["spec"]["selector"]["matchLabels"].items()
        <= service["metadata"]["labels"].items()
        for port in service["spec"]["ports"]
        if port.get("name") == endpoint["port"]
    }
    assert set(ports) == SCRAPED

    deployments = _ours(docs, "Deployment")
    for name, port in ports.items():
        [container] = deployments[name]["spec"]["template"]["spec"]["containers"]
        [target] = [p for p in container["ports"] if p["name"] == port["targetPort"]]
        for variable in container["env"]:
            if "value" in variable:
                monkeypatch.setenv(variable["name"], variable["value"])
        settings = ObsSettings.from_env()
        assert settings.enabled and settings.metrics_port == target["containerPort"], name

    server = start_scrape_server(0)
    assert server is not None
    try:
        url = f"http://127.0.0.1:{server.server_port}{endpoint['path']}"
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.status == 200
    finally:
        server.shutdown()
        server.server_close()


def test_only_the_monitoring_namespace_reaches_the_metrics_port() -> None:
    args = ("--set", "metrics.serviceMonitor.enabled=true")
    policies = _ours(
        _render(*args, "--set", "metrics.serviceMonitor.namespace=obs"), "NetworkPolicy"
    )
    for name in SCRAPED:
        rules = policies[name]["spec"]["ingress"]
        [rule] = [r for r in rules if {"protocol": "TCP", "port": 9100} in r["ports"]]
        assert rule["from"] == [
            {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "obs"}}}
        ]


def test_no_metrics_port_opens_with_the_service_monitor_off() -> None:
    docs = _render()
    assert "ServiceMonitor" not in {d["kind"] for d in docs}
    # The bundled data stores' own objects may name one.
    ours = [d for d in docs if _component(d) in SCRAPED]
    assert {d["kind"] for d in ours} >= {"Deployment", "Service", "NetworkPolicy"}
    assert "9100" not in yaml.safe_dump(ours)
