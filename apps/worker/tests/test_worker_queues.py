"""Every task goes to a queue that every shipped worker reads (#796)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from scf_worker.celery_app import celery_app

DEPLOY = Path(__file__).resolve().parents[3] / "deploy"
DEFAULT = celery_app.conf.task_default_queue


def _queues_sent_to() -> set[str]:
    celery_app.loader.import_default_modules()
    tasks = {getattr(task, "queue", None) or DEFAULT for task in celery_app.tasks.values()}
    beat = celery_app.conf.beat_schedule.values()
    return tasks | {(entry.get("options") or {}).get("queue", DEFAULT) for entry in beat}


@pytest.mark.parametrize(
    "name", ["docker-compose.yml", "docker-compose.dev.yml", "docker-compose.single-user.yml"]
)
def test_a_compose_worker_reads_every_queue(name: str) -> None:
    command = yaml.safe_load((DEPLOY / name).read_text())["services"]["worker"]["command"]
    # A worker started without -Q reads the default queue.
    read = command[command.index("-Q") + 1].split(",") if "-Q" in command else [DEFAULT]
    assert _queues_sent_to() - set(read) == set()


def test_the_helm_worker_reads_every_queue() -> None:
    values = yaml.safe_load((DEPLOY / "helm/swarm-code-factory/values.yaml").read_text())
    assert _queues_sent_to() - set(values["worker"]["queues"].split(",")) == set()
