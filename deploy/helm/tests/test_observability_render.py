"""The chart installs the alert rules, dashboards and collector Compose runs (#943)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from helm_chart_lib import CHART_DIR, RUN_STORAGE, require_helm

DEPLOY = CHART_DIR.parents[1]
OBSERVABILITY = DEPLOY / "observability"
COMPONENT = "app.kubernetes.io/component"


def _render(*settings: str, chart: Path = CHART_DIR) -> dict[tuple[str, str], dict[str, Any]]:
    command = [require_helm(), "template", "scf", str(chart), *RUN_STORAGE]
    command += ["--set", "networkPolicy.enabled=true"]
    for setting in settings:
        command += ["--set", setting]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    docs = [d for d in yaml.safe_load_all(result.stdout) if d]
    return {(d["kind"], d["metadata"]["name"]): d for d in docs}


ALL = (
    "metrics.serviceMonitor.enabled=true",
    "metrics.prometheusRule.enabled=true",
    "metrics.dashboards.enabled=true",
    "otelCollector.enabled=true",
)


def test_everything_is_off_by_default() -> None:
    docs = _render()
    assert not [name for name in docs if name[0] in ("ServiceMonitor", "PrometheusRule")]
    assert not [name for name in docs if "otel" in name[1] or "dashboards" in name[1]]
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in docs["ConfigMap", "scf-env"]["data"]


@pytest.fixture(scope="module", params=["checkout", "package"])
def docs(request, tmp_path_factory) -> dict[tuple[str, str], dict[str, Any]]:
    """The checkout's files/ are links; `helm package` puts the files themselves in."""
    if request.param == "checkout":
        return _render(*ALL)
    out = tmp_path_factory.mktemp("package")
    command = [require_helm(), "package", str(CHART_DIR), "-d", str(out)]
    subprocess.run(command, capture_output=True, check=True)
    [chart] = out.glob("*.tgz")
    return _render(*ALL, chart=chart)


def test_the_rules_are_the_ones_compose_loads(docs) -> None:
    loaded = yaml.safe_load((OBSERVABILITY / "prometheus" / "prometheus.yml").read_text())
    expected = [
        yaml.safe_load((OBSERVABILITY / "prometheus" / "rules" / Path(path).name).read_text())
        for path in loaded["rule_files"]
    ]
    rendered = [doc["spec"] for (kind, _), doc in docs.items() if kind == "PrometheusRule"]
    assert len(expected) == len(rendered) > 0
    assert all(spec in rendered for spec in expected)


def test_the_rules_select_the_jobs_the_service_monitor_names(docs) -> None:
    monitor = docs["ServiceMonitor", "scf"]["spec"]
    [endpoint] = monitor["endpoints"]
    first, second = endpoint["relabelings"]
    assert (first["targetLabel"], first["replacement"]) == ("job", "scf-$1")
    assert (second["regex"], second["targetLabel"]) == ("scf-(otel-collector)", "job")
    scraped = {
        doc["metadata"]["labels"][COMPONENT]
        for (kind, _), doc in docs.items()
        if kind == "Service"
        and monitor["selector"]["matchLabels"].items() <= doc["metadata"]["labels"].items()
        and any(port["name"] == endpoint["port"] for port in doc["spec"]["ports"])
    }
    compose = yaml.safe_load((OBSERVABILITY / "prometheus" / "prometheus.yml").read_text())
    jobs = {job["job_name"] for job in compose["scrape_configs"]} - {"prometheus"}
    assert {f"scf-{c}".replace("scf-otel", "otel") for c in scraped} == jobs


def test_the_dashboards_are_compose_s_with_the_cluster_s_data_sources(docs) -> None:
    config_map = docs["ConfigMap", "scf-dashboards"]
    assert config_map["metadata"]["labels"]["grafana_dashboard"] == "1"
    files = list((OBSERVABILITY / "grafana" / "dashboards").glob("*.json"))
    assert {f"scf-{f.name}" for f in files} == set(config_map["data"])
    for file in files:
        text = file.read_text().replace('"scf-prometheus"', '"prometheus"')
        expected = json.loads(text.replace('"scf-loki"', '"loki"'))
        assert json.loads(config_map["data"][f"scf-{file.name}"]) == expected


def test_the_collector_runs_compose_s_image_and_configuration(docs) -> None:
    compose = yaml.safe_load((DEPLOY / "docker-compose.yml").read_text())
    deployment = docs["Deployment", "scf-otel-collector"]
    [container] = deployment["spec"]["template"]["spec"]["containers"]
    # Compose's reference has the tag as well as the digest.
    repository, digest = container["image"].split("@")
    image = compose["services"]["otel-collector"]["image"]
    assert image.startswith(repository + ":") and image.endswith("@" + digest)

    config = yaml.safe_load(docs["ConfigMap", "scf-otel-collector"]["data"]["config.yaml"])
    expected = yaml.safe_load((OBSERVABILITY / "otel-collector" / "config.yaml").read_text())
    expected["exporters"]["otlp/tempo"]["endpoint"] = "tempo.monitoring:4317"
    expected["exporters"]["otlphttp/loki"]["endpoint"] = "http://loki.monitoring:3100/otlp"
    assert config == expected


def test_only_the_services_reach_the_collector_they_are_told_about(docs) -> None:
    url = docs["ConfigMap", "scf-env"]["data"]["OTEL_EXPORTER_OTLP_ENDPOINT"]
    ports = docs["Service", "scf-otel-collector"]["spec"]["ports"]
    assert url == f"http://scf-otel-collector:{ports[0]['port']}"
    otlp, scrape = docs["NetworkPolicy", "scf-otel-collector"]["spec"]["ingress"]
    assert otlp["ports"] == [{"protocol": "TCP", "port": 4318}]
    assert otlp["from"][0]["podSelector"]["matchExpressions"][1]["values"] == [
        "api", "worker", "mcp-gateway",
    ]  # fmt: skip
    assert scrape["ports"] == [{"protocol": "TCP", "port": 8889}]
    assert scrape["from"][0]["namespaceSelector"]["matchLabels"] == {
        "kubernetes.io/metadata.name": "monitoring"
    }
