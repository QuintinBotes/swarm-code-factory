"""Every beat schedule entry names a task the worker registers (#346)."""

from __future__ import annotations

from scf_worker.beat import BEAT_SCHEDULE
from scf_worker.celery_app import celery_app


def test_every_beat_entry_names_a_registered_task() -> None:
    celery_app.loader.import_default_modules()
    unknown = {
        name: e["task"] for name, e in BEAT_SCHEDULE.items() if e["task"] not in celery_app.tasks
    }
    assert BEAT_SCHEDULE
    assert unknown == {}
