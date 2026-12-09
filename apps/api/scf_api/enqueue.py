"""The API's Celery client for handing work to the worker."""

from __future__ import annotations

from functools import lru_cache
from typing import Any

#: The queue every deployed worker consumes (compose ``-Q forge,...`` and the chart's
#: ``worker.queues``); a task sent without one would sit on Celery's ``celery`` queue.
WORKER_QUEUE = "forge"


@lru_cache(maxsize=1)
def celery_app() -> Any:
    from celery import Celery

    from scf_api.settings import redis_url_from_env

    url = redis_url_from_env()
    app = Celery("forge-api-enqueue", broker=url, backend=url)
    app.conf.task_default_queue = WORKER_QUEUE
    return app
