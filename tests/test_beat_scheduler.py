"""Every shipped deployment runs exactly one Celery beat scheduler (#346).

Without one, the periodic jobs in ``scf_worker.beat`` (approval SLA sweep,
launched-run reconciler, scheduled automations...) never run. With more than
one, each job runs once per scheduler.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEPLOY = REPO_ROOT / "deploy"
CHART_TEMPLATES = DEPLOY / "helm" / "swarm-code-factory" / "templates"
COMPOSE_FILES = ["docker-compose.yml", "docker-compose.single-user.yml", "docker-compose.dev.yml"]


def _runs_beat(command: list[str]) -> bool:
    """A celery command that schedules: `celery ... beat` or `celery ... worker -B`."""
    return command[:1] == ["celery"] and ("beat" in command or "-B" in command)


@pytest.mark.parametrize("name", COMPOSE_FILES)
def test_compose_stack_runs_one_beat_on_the_single_worker(name: str) -> None:
    services = yaml.safe_load((DEPLOY / name).read_text(encoding="utf-8"))["services"]
    beats = [s for s, svc in services.items() if _runs_beat(svc.get("command") or [])]
    assert beats == ["worker"], f"{name}: beat runs in {beats}, want exactly the worker"
    # `-B` is only safe while the worker is not replicated.
    assert services["worker"].get("deploy", {}).get("replicas", 1) == 1


def test_helm_chart_runs_one_beat_deployment() -> None:
    beats = [
        path
        for path in CHART_TEMPLATES.rglob("*.yaml")
        if re.search(r'command: \["celery".*("beat"|"-B")', path.read_text(encoding="utf-8"))
    ]
    assert [p.relative_to(CHART_TEMPLATES).as_posix() for p in beats] == [
        "worker/beat-deployment.yaml"
    ]
    text = beats[0].read_text(encoding="utf-8")
    assert "replicas: 1\n" in text
    assert "type: Recreate" in text  # a rollout never overlaps two schedulers
    # Same image and environment as the worker.
    assert '"wl" .Values.worker' in text
    assert 'include "swarm-code-factory.envFrom"' in text
