"""HARD-10 AC15 — Prometheus rules + Alertmanager config are valid as code.

Hermetic (no promtool/amtool required): the recording + alert rule files parse,
every alert declares a runbook annotation, and every metric an expression
references resolves to either the frozen §4 instrument catalog
(``scf_obs.metrics.INSTRUMENT_CATALOG``, allowing the ``_bucket``/``_sum``/
``_count`` histogram suffixes) or a recording rule the same files define. The
Alertmanager config parses and every routed receiver exists. The native validators,
``promtool`` and ``amtool``, run from the images the compose file pins (docker-gated).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from compose_images import run_in_image

from scf_api.main import create_app
from scf_obs.metrics import INSTRUMENT_CATALOG

yaml = pytest.importorskip("yaml")

DEPLOY = Path(__file__).resolve().parent.parent
RULES_DIR = DEPLOY / "observability" / "prometheus" / "rules"
RULES_FILE = RULES_DIR / "scf.rules.yml"
ALERTS_FILE = RULES_DIR / "scf.alerts.yml"
SLO_FILE = RULES_DIR / "scf.slo.yml"
LEGACY_FILE = RULES_DIR / "legacy-names.rules.yml"
ALERTMANAGER_DIR = DEPLOY / "observability" / "alertmanager"
PROMETHEUS_FILE = DEPLOY / "observability" / "prometheus" / "prometheus.yml"
GUIDE = DEPLOY.parent / "docs" / "self-hosting" / "observability.md"

#: PromQL aggregation operators + keywords that are not metric selectors.
_PROMQL_KEYWORDS = frozenset(
    {
        "sum",
        "min",
        "max",
        "avg",
        "count",
        "group",
        "stddev",
        "stdvar",
        "topk",
        "bottomk",
        "quantile",
        "count_values",
        "by",
        "without",
        "on",
        "ignoring",
        "group_left",
        "group_right",
        "offset",
        "bool",
        "and",
        "or",
        "unless",
        "le",
        "inf",
        "nan",
    }
)

#: Prometheus builtin series that are always available.
_BUILTIN_METRICS = frozenset({"up"})

#: Instruments added after the rename: they have no old name (#941).
ADDED_SINCE_THE_RENAME = frozenset(
    {
        "scf_http_requests_total",
        "scf_runs_ended_total",
        "scf_run_start_delay_seconds",
        "scf_runs_open",
        "scf_run_oldest_seconds",
        "scf_task_queue_depth",
        "scf_workers",
        "scf_dependency_up",
        "scf_database_connections_ratio",
        "scf_health_sampled_at_seconds",
        "scf_backup_ok",
        "scf_backup_due_timestamp_seconds",
    }
)

#: Histogram/summary suffixes Prometheus derives from a base instrument.
_SUFFIXES = ("_bucket", "_sum", "_count")

_IDENT_RE = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
_STRING_RE = re.compile(r"\"[^\"]*\"|'[^']*'")
_GROUPING_RE = re.compile(r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)")
_MATCHER_RE = re.compile(r"\{[^}]*\}")
_DURATION_RE = re.compile(r"\[[^\]]*\]|\boffset \d+[smhdw]")


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _defined_record_names(*paths: Path) -> set[str]:
    names: set[str] = set()
    for path in paths or (RULES_FILE, ALERTS_FILE, SLO_FILE):
        for group in _load(path).get("groups", []):
            for rule in group.get("rules", []):
                if "record" in rule:
                    names.add(rule["record"])
    return names


def _all_exprs() -> list[tuple[str, str]]:
    """(source, expr) pairs across both rule files."""
    out: list[tuple[str, str]] = []
    for path in (RULES_FILE, ALERTS_FILE, SLO_FILE):
        for group in _load(path).get("groups", []):
            for rule in group.get("rules", []):
                label = rule.get("record") or rule.get("alert") or "?"
                out.append((f"{path.name}:{label}", rule["expr"]))
    return out


def _metric_candidates(expr: str) -> set[str]:
    cleaned = _STRING_RE.sub(" ", expr)
    cleaned = _GROUPING_RE.sub(" ", cleaned)
    cleaned = _MATCHER_RE.sub(" ", cleaned)
    cleaned = _DURATION_RE.sub(" ", cleaned)
    candidates: set[str] = set()
    for m in _IDENT_RE.finditer(cleaned):
        token = m.group(0)
        nxt = cleaned[m.end() : m.end() + 1]
        if nxt == "(":  # a function call, not a selector
            continue
        if token in _PROMQL_KEYWORDS:
            continue
        candidates.add(token)
    return candidates


def _resolves(token: str, records: set[str]) -> bool:
    if ":" in token:  # a recording-rule series
        return token in records
    if token in _BUILTIN_METRICS or token in INSTRUMENT_CATALOG:
        return True
    for suffix in _SUFFIXES:
        if token.endswith(suffix) and token[: -len(suffix)] in INSTRUMENT_CATALOG:
            return True
    return False


def test_rule_files_parse() -> None:
    for path in (RULES_FILE, ALERTS_FILE, SLO_FILE):
        doc = _load(path)
        assert doc.get("groups"), f"{path.name} has no rule groups"


def test_every_expr_references_known_metrics() -> None:
    records = _defined_record_names()
    unknown: list[str] = []
    for source, expr in _all_exprs():
        for token in _metric_candidates(expr):
            if not _resolves(token, records):
                unknown.append(f"{source}: {token!r}")
    assert not unknown, "expressions reference unknown metrics/series:\n" + "\n".join(unknown)


def _legacy_records() -> dict[str, str]:
    return {
        rule["record"]: rule["expr"]
        for group in _load(LEGACY_FILE)["groups"]
        for rule in group["rules"]
    }


def test_every_series_is_also_recorded_under_its_name_before_the_rename() -> None:
    """Outside dashboards and alerts on the names before the rename keep working until 0.2.0."""
    expected: dict[str, str] = {}
    for name, instrument in INSTRUMENT_CATALOG.items():
        assert name.startswith("scf_"), name
        if name in ADDED_SINCE_THE_RENAME:
            continue
        series = [f"{name}{s}" for s in _SUFFIXES] if instrument.kind == "histogram" else [name]
        expected |= {f"forge_{s.removeprefix('scf_')}": s for s in series}
    for record in _defined_record_names(RULES_FILE):
        expected[f"forge:{record.removeprefix('scf:')}"] = record
    assert _legacy_records() == expected


def test_prometheus_loads_every_rule_file() -> None:
    loaded = {Path(p).name for p in _load(PROMETHEUS_FILE)["rule_files"]}
    assert loaded == {p.name for p in RULES_DIR.glob("*.yml")}


def _alerts() -> list[dict]:
    groups = [*_load(ALERTS_FILE)["groups"], *_load(SLO_FILE)["groups"]]
    return [rule for group in groups for rule in group["rules"] if "alert" in rule]


def test_every_alert_has_runbook_and_severity() -> None:
    for rule in _alerts():
        name = rule["alert"]
        assert rule.get("labels", {}).get("severity"), f"{name} missing severity label"
        assert rule.get("annotations", {}).get("runbook"), f"{name} missing runbook annotation"
        assert rule.get("annotations", {}).get("summary"), f"{name} missing summary"


def test_every_runbook_link_is_a_heading_of_the_guide() -> None:
    """#790"""
    headings = {
        line.lstrip("# ").strip().lower().replace(" ", "-")
        for line in GUIDE.read_text(encoding="utf-8").splitlines()
        if line.startswith("#")
    }
    for rule in _alerts():
        page, _, anchor = rule["annotations"]["runbook"].partition("#")
        assert page == "docs/self-hosting/observability.md"
        assert anchor in headings, rule["alert"]


def test_expected_alerts_present() -> None:
    names = {
        rule["alert"]
        for group in _load(ALERTS_FILE)["groups"]
        for rule in group.get("rules", [])
        if "alert" in rule
    }
    for expected in ("ScfOtlpExporterDown", "ScfCostEmitFailures", "ScfAgentFailureRateHigh"):
        assert expected in names, f"missing expected alert {expected}"


def test_the_webhook_is_one_the_api_serves_and_alertmanager_reaches() -> None:
    """#790: the address is the operator's, written as the guide says."""
    [(host, path)] = re.findall(
        r"http://(\w+):8000(/[^?\s]+)\?workspace_id=", GUIDE.read_text(encoding="utf-8")
    )
    served = create_app().openapi()["paths"]
    assert "post" in served[path.replace("/alertmanager/", "/{provider}/")]

    services = _load(DEPLOY / "docker-compose.yml")["services"]
    alertmanager = services["alertmanager"]
    assert set(alertmanager["networks"]) & set(services[host]["networks"])
    mounts = [v.split(":")[1] for v in alertmanager["volumes"]]
    [webhook] = _load(ALERTMANAGER_DIR / "scf-receiver.yml")["webhook_configs"]
    secret = webhook["http_config"]["authorization"]["credentials_file"]
    for file in (webhook["url_file"], secret):
        assert str(Path(file).parent) in mounts, file


@pytest.mark.docker
def test_promtool_check_rules() -> None:
    proc = run_in_image("prometheus", "promtool check rules /rules/*.yml", f"{RULES_DIR}:/rules:ro")
    assert proc.returncode == 0, proc.stdout + proc.stderr


def _guide_receivers() -> list[str]:
    """Each ``external.yml`` the guide shows."""
    blocks = re.findall(r"```yaml\n(.*?)```", GUIDE.read_text(encoding="utf-8"), re.DOTALL)
    return [b for b in blocks if "_configs:" in b]


@pytest.mark.docker
@pytest.mark.parametrize("external", [None, *_guide_receivers()])
@pytest.mark.parametrize("scf", [False, True], ids=["no-inbox", "inbox"])
def test_alerts_go_to_the_operator_and_also_to_scf(
    tmp_path: Path, external: str | None, scf: bool
) -> None:
    """#942: start.sh builds a config Alertmanager accepts from the operator's files."""
    if external:
        (tmp_path / "external.yml").write_text(external.rstrip())  # an editor may drop the newline
    if scf:
        (tmp_path / "webhook-url").write_text("http://api:8000/x")
    tmp_path.chmod(0o755)
    proc = run_in_image(
        "alertmanager",
        "set -e; sh /etc/alertmanager/start.sh --version >&2; cat /alertmanager/alertmanager.yml;"
        " for s in critical warning; do echo; echo '---';"
        " amtool config routes test --config.file=/alertmanager/alertmanager.yml severity=$s; done",
        f"{ALERTMANAGER_DIR}:/etc/alertmanager:ro",
        f"{tmp_path}:/run/secrets/alertmanager:ro",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    config, *routed = proc.stdout.split("---\n")
    assert [r.split() for r in routed] == [["scf,external"]] * 2
    receivers = {r.pop("name"): r for r in yaml.safe_load(config)["receivers"]}
    assert receivers["external"] == (yaml.safe_load(external) if external else {})
    assert bool(receivers["scf"]) is scf
    assert ("WARNING" in proc.stderr) is (external is None)


def test_the_guide_shows_every_receiver_the_issue_names() -> None:
    shown = {key for block in _guide_receivers() for key in yaml.safe_load(block)}
    assert shown == {"slack_configs", "pagerduty_configs", "email_configs", "webhook_configs"}
