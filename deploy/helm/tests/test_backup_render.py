"""The chart's backup CronJob is off by default and refuses half a configuration (#939)."""

from __future__ import annotations

import subprocess

import pytest
import yaml
from helm_chart_lib import CHART_DIR, RUN_STORAGE, require_helm

DEPLOY = CHART_DIR.parents[1]
ON = {"enabled": True, "existingClaim": "backups", "withoutKeys": True}


def _render(**backup: object) -> subprocess.CompletedProcess[str]:
    command = [require_helm(), "template", "scf", str(CHART_DIR), *RUN_STORAGE, "-f", "-"]
    values = yaml.safe_dump({"backup": backup, "networkPolicy": {"enabled": True}})
    return subprocess.run(command, input=values, capture_output=True, text=True, check=False)


def _docs(**backup: object) -> dict[tuple[str, str], dict]:
    done = _render(**backup)
    assert done.returncode == 0, done.stderr
    docs = [doc for doc in yaml.safe_load_all(done.stdout) if doc]
    return {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs}


def test_off_by_default() -> None:
    assert not [name for kind, name in _docs() if name == "scf-backup"]


@pytest.mark.parametrize(
    ("missing", "message"),
    [("existingClaim", "backup.existingClaim"), ("withoutKeys", "backup.certificate")],
)
def test_half_a_configuration_is_refused(missing: str, message: str) -> None:
    done = _render(**{key: value for key, value in ON.items() if key != missing})
    assert done.returncode != 0 and message in done.stderr


def test_the_cronjob_runs_the_script_and_image_compose_runs() -> None:
    docs = _docs(**ON)
    script = docs["ConfigMap", "scf-backup"]["data"]["scf-backup.sh"]
    assert script.strip() == (DEPLOY / "backup" / "scf-backup.sh").read_text().strip()
    pod = docs["CronJob", "scf-backup"]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    [container] = pod["containers"]
    compose = yaml.safe_load((DEPLOY / "docker-compose.yml").read_text())
    assert container["image"].split("@")[1] == compose["services"]["backup"]["image"].split("@")[1]
    tmp = next(volume for volume in pod["volumes"] if volume["name"] == "tmp")
    assert tmp["emptyDir"] == {"medium": "Memory"}  # the keys pass through it


def test_the_backup_pod_reaches_the_bundled_database() -> None:
    def allowed(docs: dict) -> list[str]:
        rule = docs["NetworkPolicy", "scf-datastores"]["spec"]["ingress"][0]
        return rule["from"][0]["podSelector"]["matchExpressions"][1]["values"]

    assert "backup" in allowed(_docs(**ON))
    assert "backup" not in allowed(_docs())
