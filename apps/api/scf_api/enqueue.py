"""The API's Celery client for handing work to the worker."""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from scf_contracts.legacy_names import CELERY_QUEUE

#: The queue every deployed worker consumes (compose ``-Q scf,...`` and the chart's
#: ``worker.queues``); a task sent without one would sit on Celery's ``celery`` queue.
#: Workers also drain the pre-rename ``forge`` queue until 0.2.0.
WORKER_QUEUE = CELERY_QUEUE

#: Message header of a failed task an admin sent again (#950); its value is this retry's id.
RETRY_HEADER = "scf_retry"


@lru_cache(maxsize=1)
def celery_app() -> Any:
    from celery import Celery

    from scf_api.settings import redis_url_from_env

    url = redis_url_from_env()
    app = Celery("scf-api-enqueue", broker=url, backend=url)
    app.conf.task_default_queue = WORKER_QUEUE
    return app
