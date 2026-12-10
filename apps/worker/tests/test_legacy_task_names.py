"""Celery task names from before the rename still run until 0.2.0.

A message queued before the upgrade, or sent by a beat schedule written then, names
``forge.<x>`` (and one task its old module path); the worker registers each such name
as an alias of the renamed task and also consumes the old ``forge`` queue.
"""

from __future__ import annotations

import logging

import pytest
from celery import Celery

from scf_contracts import legacy_names
from scf_worker.celery_app import celery_app, legacy_task_names, register_legacy_task_names


def test_the_default_queue_and_task_names_are_scf() -> None:
    celery_app.loader.import_default_modules()
    assert celery_app.conf.task_default_queue == "scf"
    assert "scf.agent.run" in celery_app.tasks
    assert not [name for name in celery_app.tasks if name.startswith("forge")]


def test_every_renamed_task_keeps_its_old_name() -> None:
    celery_app.loader.import_default_modules()
    names = legacy_task_names()
    assert names["forge.agent.run"] == "scf.agent.run"
    assert names["forge.pm.process_webhook"] == "scf.pm.process_webhook"
    assert (
        names["forge_worker.tasks.incident.run_incident_diagnosis"]
        == "scf_worker.tasks.incident.run_incident_diagnosis"
    )
    assert all(new in celery_app.tasks for new in names.values())


def test_an_old_name_runs_the_same_task_and_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    app = Celery("t", set_as_current=False)
    app.conf.task_always_eager = True
    calls: list[tuple[str, int]] = []

    @app.task(bind=True, name="scf.demo.add")
    def add(self: object, a: int, b: int) -> int:
        calls.append((self.name, a + b))  # type: ignore[attr-defined]
        return a + b

    @app.task(name="scf.demo.plain")
    def plain() -> str:
        return "ok"

    legacy_names._warned.clear()
    added = register_legacy_task_names(app)
    assert {"forge.demo.add", "forge.demo.plain"} <= set(added)
    assert register_legacy_task_names(app) == []  # idempotent

    with caplog.at_level(logging.WARNING):
        assert app.tasks["forge.demo.add"].apply(args=(2, 3)).get() == 5
        assert app.tasks["forge.demo.add"].apply(args=(1, 1)).get() == 2
        assert app.tasks["scf.demo.add"].apply(args=(0, 1)).get() == 1
        assert app.tasks["forge.demo.plain"].apply().get() == "ok"

    assert calls == [("forge.demo.add", 5), ("forge.demo.add", 2), ("scf.demo.add", 1)]
    warnings = [r.getMessage() for r in caplog.records if "is deprecated" in r.getMessage()]
    assert warnings == [
        "Celery task forge.demo.add is deprecated, use scf.demo.add (removed in 0.2.0)",
        "Celery task forge.demo.plain is deprecated, use scf.demo.plain (removed in 0.2.0)",
    ]
