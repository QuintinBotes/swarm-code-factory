"""The SLO and platform alerts fire when they should and stay quiet otherwise (#941)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from compose_images import run_in_image

PROMETHEUS = Path(__file__).resolve().parent.parent / "observability" / "prometheus"
CASES = Path(__file__).resolve().parent / "prometheus" / "scf.test.yml"


@pytest.mark.docker
def test_promtool_runs_the_cases() -> None:
    proc = run_in_image(
        "prometheus",
        "promtool check rules /rules/*.yml && promtool test rules /cases/scf.test.yml",
        f"{PROMETHEUS / 'rules'}:/rules:ro",
        f"{CASES.parent}:/cases:ro",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_every_new_alert_has_a_case_that_fires_it() -> None:
    rules = [
        rule
        for name in ("scf.alerts.yml", "scf.slo.yml")
        for group in yaml.safe_load((PROMETHEUS / "rules" / name).read_text())["groups"]
        if group["name"] in ("scf_platform_health", "scf_slo_burn")
        for rule in group["rules"]
    ]
    fired = {
        check["alertname"]
        for case in yaml.safe_load(CASES.read_text())["tests"]
        for check in case.get("alert_rule_test", [])
        if check.get("exp_alerts")
    }
    assert fired >= {rule["alert"] for rule in rules}
