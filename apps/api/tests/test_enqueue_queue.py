"""Work the API hands to the worker lands on the queue deployed workers consume."""

from __future__ import annotations

import re
from pathlib import Path

from scf_api import enqueue

API = Path(enqueue.__file__).parent
DEPLOY = API.parents[2] / "deploy"


def test_the_api_client_defaults_to_the_worker_queue(monkeypatch) -> None:
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    enqueue.celery_app.cache_clear()
    try:
        assert enqueue.celery_app().conf.task_default_queue == enqueue.WORKER_QUEUE
    finally:
        enqueue.celery_app.cache_clear()


def test_every_deployed_worker_consumes_that_queue() -> None:
    queues = [
        *re.findall(r'"-Q", "([^"]+)"', (DEPLOY / "docker-compose.yml").read_text()),
        *re.findall(r'"-Q", "([^"]+)"', (DEPLOY / "docker-compose.single-user.yml").read_text()),
        *re.findall(
            r"^\s+queues:\s*\"?([^\"\n]+)",
            (DEPLOY / "helm/swarm-code-factory/values.yaml").read_text(),
            re.M,
        ),
    ]
    assert queues
    assert all(enqueue.WORKER_QUEUE in q.split(",") for q in queues), queues
    # Messages queued before the rename sit on "forge": every worker drains it until 0.2.0.
    assert all("forge" in q.split(",") for q in queues), queues


def test_no_other_api_module_builds_its_own_celery_client() -> None:
    """A second client would not carry the default queue."""
    builders = [
        p.relative_to(API).as_posix()
        for p in API.rglob("*.py")
        if "Celery(" in p.read_text() and p.name != "enqueue.py"
    ]
    assert builders == []
